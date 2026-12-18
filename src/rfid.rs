use crate::{
    consts::{PHONE_REPEAT_MS, PHONE_TAP_BUDGET_MS, RFID_RETRY_INIT_MS},
    state::{GlobalState, MenuScene, Scene, current_epoch},
    structs::{AssignCardResponsePacket, CardInfoResponsePacket, PhoneProof, SolveConfirmPacket},
    translations::{TranslationKey, get_translation},
    utils::phone::{self, Hex, SelectAnswer},
};
use core::fmt::Write;
use embassy_futures::select::{Either, select};
use embassy_time::{Duration, Instant, Timer};
use esp_hal_mfrc522::{AntennaGain, Error, Interface, IsoDep, Key, KeyType, Mfrc522, Uid};

#[cfg(feature = "v3")]
use esp_hal::time::Rate;
#[cfg(feature = "v3")]
use esp_hal::{
    dma_rx_buffer, dma_tx_buffer,
    gpio::AnyPin,
    spi::{Mode, master::Spi},
};

#[embassy_executor::task]
pub async fn rfid_task(
    #[cfg(feature = "v4")] i2c: crate::utils::shared_i2c::SharedI2C,
    #[cfg(feature = "v4")] mut buzzer: esp_hal::ledc::channel::Channel<
        'static,
        esp_hal::ledc::LowSpeed,
    >,
    #[cfg(feature = "v3")] miso: AnyPin<'static>,
    #[cfg(feature = "v3")] mosi: AnyPin<'static>,
    #[cfg(feature = "v3")] sck: AnyPin<'static>,
    #[cfg(feature = "v3")] cs_pin: adv_shift_registers::wrappers::ShifterPin,
    #[cfg(feature = "v3")] spi: esp_hal::peripherals::SPI2<'static>,
    #[cfg(feature = "v3")] dma_chan: esp_hal::peripherals::DMA_CH0<'static>,
    global_state: GlobalState,
) {
    #[cfg(feature = "v4")]
    let mut mfrc522 = {
        let driver = esp_hal_mfrc522::I2cInterface::new(i2c, 0x28);
        esp_hal_mfrc522::Mfrc522::new(driver)
    };

    #[cfg(feature = "v3")]
    let Ok(dma_tx_buf) = dma_tx_buffer!(512) else {
        log::error!("Dma tx buf failed");
        crate::utils::error_log::add_error(crate::utils::error_log::codes::RFID_DMA_TX_INIT_FAILED);
        return;
    };
    #[cfg(feature = "v3")]
    let Ok(dma_rx_buf) = dma_rx_buffer!(512) else {
        log::error!("Dma rx buf failed");
        crate::utils::error_log::add_error(crate::utils::error_log::codes::RFID_DMA_RX_INIT_FAILED);
        return;
    };

    #[cfg(feature = "v3")]
    let Ok(spi) = Spi::new(
        spi,
        esp_hal::spi::master::Config::default()
            .with_frequency(Rate::from_khz(400))
            .with_mode(Mode::_0),
    )
    .map(|s| {
        s.with_sck(sck)
            .with_miso(miso)
            .with_mosi(mosi)
            .with_dma(dma_chan)
            .with_buffers(dma_rx_buf, dma_tx_buf)
            .into_async()
    }) else {
        log::error!("Rfid task error while creating Spi instance!");
        crate::utils::error_log::add_error(crate::utils::error_log::codes::RFID_SPI_CREATE_FAILED);
        return;
    };

    #[cfg(feature = "v3")]
    let mut mfrc522 = {
        let Ok(spi) = embedded_hal_bus::spi::ExclusiveDevice::new(spi, cs_pin, embassy_time::Delay)
        else {
            log::error!("Spi bus init failed (cs set high failed)");
            crate::utils::error_log::add_error(
                crate::utils::error_log::codes::RFID_SPI_BUS_INIT_FAILED,
            );
            return;
        };

        esp_hal_mfrc522::Mfrc522::new(esp_hal_mfrc522::SpiInterface::new(spi))
    };

    init_until_ready(&mut mfrc522).await;
    log::debug!("PCD ver: {:?}", mfrc522.version().await);

    let mut rfid_sleep = false;
    let mut last_card = (0, Instant::now());
    loop {
        Timer::after(Duration::from_millis(10)).await;
        crate::bench!(RFID_POLL);
        if crate::power::is_sleeping() != rfid_sleep {
            rfid_sleep = crate::power::is_sleeping();

            if rfid_sleep {
                _ = mfrc522.power_down().await;
            } else {
                _ = mfrc522.power_up().await;
                Timer::after_millis(100).await;
                init_until_ready(&mut mfrc522).await;
            }
        }

        if rfid_sleep {
            Timer::after(Duration::from_millis(500)).await;
            continue;
        }

        #[cfg(feature = "v4")]
        if global_state.buzzer_sound_test.try_take().is_some() {
            beep_card_scan(&mut buzzer, true).await;
            continue;
        }

        let Some(card) = next_card(&mut mfrc522).await else {
            continue;
        };
        let card_uid = card.uid;
        log::info!("Card UID: {card_uid}");

        let last_scan_time = Instant::now()
            .saturating_duration_since(last_card.1)
            .as_millis();
        let is_server_connected =
            cfg!(feature = "qa") || global_state.status.read(|s| s.server_connected) == Some(true);

        let is_phone = card.phone.is_some();
        let repeat_ms = if is_phone { PHONE_REPEAT_MS } else { 500 };
        let repeat = last_card.0 == card_uid && last_scan_time < repeat_ms;
        if repeat && is_phone {
            // a held phone keeps coming back: it stays one tap until it's taken away
            last_card.1 = Instant::now();
        }
        if repeat || !is_server_connected {
            log::warn!(
                "Skipping card scan: {last_scan_time:?} {card_uid} {}",
                last_card.0
            );
            continue;
        }
        last_card = (card_uid, Instant::now());
        #[cfg(feature = "v4")]
        beep_card_scan(&mut buzzer, false).await;

        // qa only checks that cards are read
        if cfg!(feature = "qa") {
            #[cfg(feature = "qa")]
            crate::qa::send_qa_resp(crate::qa::QaSignal::Rfid(card_uid));
            _ = mfrc522.halt().await;
            continue;
        }

        handle_card(&mut mfrc522, &card, &global_state).await;
    }
}

/// A scanned card and the reader's selection.
struct Card {
    uid: u128,
    selected: Option<Uid>,
    /// A phone with the FKMTime app and the proof it signed: `uid` is its phone id, and phones
    /// need no signing.
    phone: Option<PhoneProof>,
}

/// The next scanned card from the reader. A card that speaks ISO-DEP may be a phone with the
/// FKMTime app, which gives its phone id instead of its (random) UID.
async fn next_card<I: Interface>(mfrc522: &mut Mfrc522<I>) -> Option<Card> {
    if !matches!(mfrc522.is_new_card_present().await, Ok(true)) {
        return None;
    }
    let start = Instant::now();
    let mut selected = mfrc522.select().await.ok()?;
    if selected.supports_iso_dep() {
        log::info!(
            "[PHONE] SAK {:#04X}: ISO-DEP, asking for the app",
            selected.sak()
        );
        let tap = read_phone(mfrc522, start).await;
        log::info!("[PHONE] select to done: {} ms", start.elapsed().as_millis());
        match tap {
            PhoneTap::Phone(id, proof) => {
                return Some(Card {
                    uid: id.into(),
                    selected: Some(selected),
                    phone: Some(proof),
                });
            }
            PhoneTap::Failed => return None,
            // back in ISO 14443-3 like any card: its UID, and MIFARE Classic on cards that have
            // it as well (SAK 0x28)
            PhoneTap::NotPhone => selected = reselect(mfrc522).await.unwrap_or(selected),
        }
        // a phone without the app (or before it's ready) has only its random UID, new on every
        // tap: it identifies nothing
        if is_random_uid(&selected) {
            log::info!("[PHONE] random UID {:02X?}, ignored", selected.as_bytes());
            return None;
        }
    }
    Some(Card {
        uid: selected.to_u128(),
        selected: Some(selected),
        phone: None,
    })
}

/// A random UID (ISO/IEC 14443-3: 4 bytes starting with `08`), as phones send.
fn is_random_uid(uid: &Uid) -> bool {
    matches!(uid.as_bytes(), [0x08, _, _, _])
}

/// What a card with ISO-DEP turned out to be.
enum PhoneTap {
    /// The FKMTime app signed: its phone id and proof.
    Phone(u64, PhoneProof),
    /// No ISO-DEP answer, or no FKMTime app: a card like any other.
    NotPhone,
    /// The app answered, then the exchange failed (phone moved away, timeout): no card.
    Failed,
}

/// Asks an ISO-DEP card for the FKMTime app (SPEC-014): RATS, SELECT, SIGN, then S(DESELECT).
/// Logs every step, so the signature can be checked offline.
async fn read_phone<I: Interface>(mfrc522: &mut Mfrc522<I>, start: Instant) -> PhoneTap {
    let deadline = start + Duration::from_millis(PHONE_TAP_BUDGET_MS);
    let step = Instant::now();
    let mut iso = match mfrc522.iso_dep().await {
        Ok(iso) => iso,
        Err(e) => {
            log::info!(
                "[PHONE] RATS failed after {} us: {e}",
                step.elapsed().as_micros()
            );
            return PhoneTap::NotPhone;
        }
    };
    let ats = iso.ats();
    log::info!(
        "[PHONE] ATS {} in {} us: FSCI {} (FSC {}), FWI {} (FWT {} us), SFGI {}",
        Hex(ats.as_bytes()),
        step.elapsed().as_micros(),
        ats.fsci(),
        ats.fsc(),
        ats.fwi(),
        ats.fwt().as_micros(),
        ats.sfgi()
    );

    let tap = phone_exchange(&mut iso, deadline).await;
    let step = Instant::now();
    let deselect = iso.deselect().await;
    log::info!(
        "[PHONE] DESELECT {deselect:?} in {} us",
        step.elapsed().as_micros()
    );
    tap
}

/// SELECT of the FKMTime app, then SIGN of a fresh nonce.
async fn phone_exchange<I: Interface>(iso: &mut IsoDep<'_, I>, deadline: Instant) -> PhoneTap {
    let mut answer = [0; 128];
    let Ok(len) = apdu(iso, "SELECT", &phone::SELECT, &mut answer, deadline).await else {
        return PhoneTap::NotPhone;
    };
    let public_key = match phone::parse_select(&answer[..len]) {
        SelectAnswer::V1 { flags, public_key } => {
            log::info!("[PHONE] FKMTime app v1, flags {flags:#04X}");
            public_key
        }
        SelectAnswer::NotFound => {
            log::info!("[PHONE] no FKMTime app (6A82), using the UID");
            return PhoneTap::NotPhone;
        }
        SelectAnswer::Other => {
            log::info!(
                "[PHONE] SELECT answer {} isn't v1, using the UID",
                Hex(&answer[..len])
            );
            return PhoneTap::NotPhone;
        }
    };

    let mut nonce = [0; phone::NONCE_LEN];
    _ = getrandom::fill(&mut nonce);
    let station_id = crate::utils::get_efuse_u32();
    let sign = phone::sign_command(station_id, &nonce);
    let Ok(len) = apdu(iso, "SIGN", &sign, &mut answer, deadline).await else {
        return PhoneTap::Failed;
    };
    let Some(signature) = phone::parse_sign(&answer[..len]) else {
        log::warn!("[PHONE] SIGN refused: {}", Hex(&answer[..len]));
        return PhoneTap::Failed;
    };

    let id = phone::phone_id(&public_key);
    log::info!("[PHONE] phone id {id:#018X} = {id}");
    log::info!("[PHONE] public key {}", Hex(&public_key));
    log::info!(
        "[PHONE] station id {station_id:#010X}, nonce {}",
        Hex(&nonce)
    );
    log::info!("[PHONE] signature {}", Hex(&signature));
    PhoneTap::Phone(
        id,
        PhoneProof {
            public_key,
            nonce,
            signature,
        },
    )
}

/// Sends one APDU within the tap's deadline, logging it, the answer and the time it took.
async fn apdu<I: Interface>(
    iso: &mut IsoDep<'_, I>,
    name: &str,
    command: &[u8],
    answer: &mut [u8],
    deadline: Instant,
) -> Result<usize, Error> {
    log::info!("[PHONE] -> {name} {}", Hex(command));
    let step = Instant::now();
    let left =
        core::time::Duration::from_micros(deadline.saturating_duration_since(step).as_micros());
    let res = iso.exchange(command, answer, left).await;
    match res {
        Ok(len) => log::info!(
            "[PHONE] <- {} in {} us",
            Hex(&answer[..len]),
            step.elapsed().as_micros()
        ),
        Err(e) => log::warn!(
            "[PHONE] {name} failed after {} us: {e}",
            step.elapsed().as_micros()
        ),
    }
    res
}

/// Wakes and selects the card again after an ISO-DEP attempt (S(DESELECT) halts it; a card that
/// missed RATS may need a second WUPA).
async fn reselect<I: Interface>(mfrc522: &mut Mfrc522<I>) -> Option<Uid> {
    for _ in 0..2 {
        if matches!(mfrc522.wakeup_a().await, Ok(_) | Err(Error::Collision)) {
            return mfrc522.select().await.ok();
        }
    }
    log::warn!("[PHONE] card didn't wake up again, keeping its first selection");
    None
}

/// Re-initializes the reader until it answers (logs the failure once).
async fn init_until_ready<I: Interface>(mfrc522: &mut Mfrc522<I>) {
    let mut error_logged = false;
    loop {
        _ = mfrc522.init().await;
        if matches!(mfrc522.is_initialized().await, Ok(true)) {
            // receiver gain (the soft reset in `init` puts it back to 33 dB): longer read range,
            // the field and its current stay the same
            _ = mfrc522.set_antenna_gain(AntennaGain::Db48).await;
            return;
        }

        log::error!("MFRC522 init failed! Try to power cycle to module! Retrying...");
        if !error_logged {
            crate::utils::error_log::add_error(crate::utils::error_log::codes::RFID_INIT_FAILED);
            error_logged = true;
        }
        Timer::after(Duration::from_millis(RFID_RETRY_INIT_MS)).await;
    }
}

/// Card key derived from the server token: token bytes, then two zero bytes.
fn token_key() -> [u8; 6] {
    let mut key = [0; 6];
    key[..4].copy_from_slice(&crate::state::SESSION.read(|s| s.fkm_token).to_be_bytes());
    key
}

/// Sector trailer with `key` as key A and B and the default access bits.
fn sector_trailer(key: &[u8; 6]) -> [u8; 16] {
    let mut buff = [0u8; 16];
    buff[..6].copy_from_slice(key);
    buff[6..10].copy_from_slice(&[0xFF, 0x07, 0x80, 0x69]);
    buff[10..].copy_from_slice(key);
    buff
}

/// Locks sector 15 with the token key and stores the uid in block 62.
async fn sign_card<I: Interface>(
    mfrc522: &mut Mfrc522<I>,
    card: &Uid,
    card_uid: u128,
) -> Result<(), &'static str> {
    let key = token_key();
    mfrc522
        .authenticate(KeyType::A, 63, &Key::DEFAULT, card)
        .await
        .map_err(|_| "default key auth failed")?;
    mfrc522
        .write_block(63, &sector_trailer(&key))
        .await
        .map_err(|_| "trailer write failed")?;
    mfrc522
        .authenticate(KeyType::A, 63, &Key(key), card)
        .await
        .map_err(|_| "token key auth failed")?;
    mfrc522
        .write_block(62, &card_uid.to_be_bytes())
        .await
        .map_err(|_| "secured rfid info write failed")
}

/// Clears block 62 and restores the default key on sector 15.
async fn unsign_card<I: Interface>(
    mfrc522: &mut Mfrc522<I>,
    card: &Uid,
) -> Result<(), &'static str> {
    mfrc522
        .authenticate(KeyType::A, 63, &Key(token_key()), card)
        .await
        .map_err(|_| "token key auth failed")?;
    _ = mfrc522.write_block(62, &[0; 16]).await;
    mfrc522
        .write_block(63, &sector_trailer(&Key::DEFAULT.0))
        .await
        .map_err(|_| "cannot unsecure card")
}

/// Whether block 62 (readable with the token key) holds this card's uid.
async fn is_card_secured<I: Interface>(
    mfrc522: &mut Mfrc522<I>,
    card: &Uid,
    card_uid: u128,
) -> bool {
    if mfrc522
        .authenticate(KeyType::A, 63, &Key(token_key()), card)
        .await
        .is_err()
    {
        log::error!("Cannot auth card!");
        return false;
    }

    match mfrc522.read_block(62).await {
        Ok(buff) if u128::from_be_bytes(buff) == card_uid => true,
        Ok(buff) => {
            log::error!("Card is not secure!");
            log::debug!("read data: {buff:?}");
            false
        }
        Err(_) => {
            log::error!("Cannot read secured rfid info!");
            false
        }
    }
}

/// Card mode with secure RFID: signs the card like the Signing menu does. A card already signed
/// with this competition's key counts as signed too. Returns whether the card is signed now.
async fn sign_for_assignment<I: Interface>(
    mfrc522: &mut Mfrc522<I>,
    card: &Uid,
    card_uid: u128,
) -> bool {
    let Err(e) = sign_card(mfrc522, card, card_uid).await else {
        return true;
    };
    log::warn!("[RFID] card mode sign: {e}");

    // a failed authentication leaves the card idle: wake and select it again to check whether
    // it already carries our signature
    _ = mfrc522.stop_crypto1().await;
    if mfrc522.wakeup_a().await.is_err() {
        return false;
    }
    match mfrc522.select().await {
        Ok(uid) if uid.to_u128() == card_uid => is_card_secured(mfrc522, &uid, card_uid).await,
        _ => false,
    }
}

/// How long the answer to a card tapped in card mode stays on screen.
const ASSIGN_RESULT_MS: u64 = 2000;

/// Card mode: asks the server to assign the tapped card, then shows its answer for a moment
/// (the mode's own lines come back after it).
async fn assign_card(global_state: &GlobalState, card_uid: u128, signed: bool) {
    // sent again after a Wi-Fi drop, like a card lookup. The server does not recognise a copy of
    // a request it already handled: if only the reply was lost, the copy is answered with an
    // error (the station's person was cleared, or the card is now taken) although the card was
    // assigned; the panel shows the real result
    let resp = crate::ws::request_resending::<AssignCardResponsePacket>(
        crate::structs::TimerPacketInner::AssignCardRequest {
            card_id: card_uid as u64,
            signed,
            sign_key: crate::state::SETTINGS.read(|s| s.sign_key),
        },
        Duration::from_millis(crate::consts::WS_RESEND_TIMEOUT_MS),
    )
    .await;

    match resp {
        Ok(resp) => {
            show_message(global_state, (resp.line1, resp.line2), ASSIGN_RESULT_MS).await;
        }
        Err(e) => {
            log::error!("Card assignment error: {:?}", e.error);
            let error = e.error;
            global_state
                .ui
                .update(|u| u.error_text = Some(error.clone()));
            Timer::after_millis(ASSIGN_RESULT_MS).await;
            // unless something else replaced (or dismissed) it meanwhile
            global_state.ui.update(|u| {
                if u.error_text.as_ref() == Some(&error) {
                    u.error_text = None;
                }
            });
        }
    }
}

async fn handle_card<I: Interface>(
    mfrc522: &mut Mfrc522<I>,
    card: &Card,
    global_state: &GlobalState,
) {
    let card_uid = card.uid;
    let phone = card.phone.is_some();
    if let Some(selected) = &card.selected {
        if !crate::state::SESSION.read(|s| s.trust_server) {
            log::error!("Skipping card scan. Server not trusted!");
            global_state
                .ui
                .update(|u| u.error_text = Some("Server NOT Trusted!".into()));
            _ = mfrc522.halt().await;
            return;
        }

        let menu_scene = global_state.ui.read(|u| u.menu_scene);
        if phone && matches!(menu_scene, Some(MenuScene::Signing | MenuScene::Unsigning)) {
            log::info!("[PHONE] phones need no signing, skipping the sign/unsign scene");
            _ = mfrc522.halt().await;
            return;
        }
        let sign_res = match menu_scene {
            Some(MenuScene::Signing) => Some(sign_card(mfrc522, selected, card_uid).await),
            Some(MenuScene::Unsigning) => Some(unsign_card(mfrc522, selected).await),
            _ => None,
        };

        if let Some(res) = sign_res {
            if let Err(e) = res {
                log::error!("[RFID] sign/unsign: {e}");
            }

            global_state.sign_unsign_progress.signal(res.is_ok());
            crate::state::notify();
            _ = mfrc522.halt().await;
            _ = mfrc522.stop_crypto1().await;
            return;
        }

        if global_state.solve.read(|s| s.scene == Scene::CardAssign) {
            // a phone can't carry the sector-15 signature: it proved itself by signing the nonce
            let signed = phone
                || !crate::state::SESSION.read(|s| s.secure_rfid)
                || sign_for_assignment(mfrc522, selected, card_uid).await;
            _ = mfrc522.halt().await;
            _ = mfrc522.stop_crypto1().await;
            assign_card(global_state, card_uid, signed).await;
            return;
        }

        if crate::state::SESSION.read(|s| s.secure_rfid) {
            if phone {
                log::info!("[PHONE] phones need no signing, skipping the secured card check");
            } else if !is_card_secured(mfrc522, selected, card_uid).await {
                _ = mfrc522.halt().await;
                _ = mfrc522.stop_crypto1().await;
                return;
            }
        }
    }

    // only a card starting an attempt: the server refuses it once the round is over, which must
    // not hit the competitor's confirming tap (e.g. of a last attempt a delegate resolved)
    let is_competitor = global_state.solve.read(|s| s.current_competitor.is_none());

    // the competitor's confirming tap, which goes on to submit the attempt: only it shows
    // "Sending..." when slow (other scans just move on once answered)
    let submits = global_state.solve.read(|s| {
        s.scene == Scene::Finished
            && s.time_confirmed
            && s.current_judge.is_some()
            && s.current_competitor == Some(card_uid as u64)
    });

    // read-only, so a Wi-Fi drop doesn't lose the scan: it is sent again after the reconnect
    let request = crate::ws::request_resending::<CardInfoResponsePacket>(
        crate::structs::TimerPacketInner::CardInfoRequest {
            card_id: card_uid as u64,
            is_competitor,
            attendance_device: None,
            sign_key: crate::state::SETTINGS.read(|s| s.sign_key),
            phone: card.phone.clone(),
        },
        Duration::from_millis(crate::consts::WS_RESEND_TIMEOUT_MS),
    );
    let resp = if submits {
        show_sending_when_slow(global_state, request).await
    } else {
        request.await
    };

    match resp {
        Ok(resp) => process_card_info_response(resp, global_state).await,
        Err(e) => global_state.show_api_error(e).await,
    }
    // an error or a message drawn meanwhile ranks above it on screen, so it can go only now
    global_state.ui.update(|u| u.sending = false);

    if card.selected.is_some() {
        _ = mfrc522.halt().await;
        if crate::state::SESSION.read(|s| s.secure_rfid) {
            _ = mfrc522.stop_crypto1().await;
        }
    }
}

/// What to do after the state was updated for a scanned card.
enum CardAction {
    Nothing,
    EmptyGroups,
    SendSolve(crate::structs::TimerPacketInner),
    SameCards,
}

async fn process_card_info_response(resp: CardInfoResponsePacket, global_state: &GlobalState) {
    // a card scanned after an error (e.g. the wrong card first) answers it: the scan
    // must not be swallowed behind the old error screen
    global_state.ui.update(|u| u.error_text = None);
    if global_state.should_skip_other_actions() {
        return;
    }

    let action = global_state.solve.update(move |s| match s.scene {
        Scene::WaitingForCompetitor if s.current_competitor.is_none() && resp.can_compete => {
            s.competitor_display = Some(resp.display);
            s.current_competitor = Some(resp.card_id);

            let competitor_locale = crate::translations::get_locale_index(&resp.country_iso2);
            if competitor_locale != crate::translations::current_locale_index() {
                crate::translations::select_locale_idx(competitor_locale);
            }

            match resp.possible_groups.first() {
                Some(group) if resp.possible_groups.len() == 1 => {
                    s.set_group(group.clone());
                    s.scene = if s.solve_time.is_some() {
                        Scene::Finished
                    } else {
                        Scene::CompetitorInfo
                    };
                    CardAction::Nothing
                }
                Some(_) => {
                    s.possible_groups = resp.possible_groups;
                    s.scene = Scene::GroupSelect;
                    CardAction::Nothing
                }
                None => CardAction::EmptyGroups,
            }
        }
        Scene::Finished => {
            if s.current_competitor != Some(resp.card_id) && s.time_confirmed {
                s.current_judge = Some(resp.card_id);
                return CardAction::Nothing;
            }

            if s.current_competitor == Some(resp.card_id) && s.time_confirmed {
                let Some(current_judge) = s.current_judge else {
                    return CardAction::SameCards;
                };
                let Some(group_id) = s.solve_group.as_ref().map(|g| g.group_id.clone()) else {
                    log::error!("Solve group is none! (How would that happen?)");
                    crate::log_once!(crate::utils::error_log::codes::RFID_SOLVE_GROUP_MISSING);
                    return CardAction::Nothing;
                };
                let Some(solve_time) = s.solve_time else {
                    log::error!("Solve time is none!");
                    return CardAction::Nothing;
                };

                if !crate::state::SESSION.read(|s| s.trust_server) {
                    log::error!("Skipping solve send. Server not trusted!");
                    return CardAction::Nothing;
                }

                let inspection_time = match s.inspection_end.and(s.inspection_ms()) {
                    Some(ms) if s.use_inspection() => ms as i64,
                    _ => 0,
                };
                let session_id = s
                    .session_id
                    .get_or_insert_with(crate::state::new_session_id)
                    .clone();

                return CardAction::SendSolve(crate::structs::TimerPacketInner::Solve {
                    solve_time,
                    penalty: s.penalty.unwrap_or(0) as i64,
                    competitor_id: resp.card_id,
                    judge_id: current_judge,
                    timestamp: current_epoch(),
                    session_id,
                    delegate: false,
                    inspection_time,
                    group_id,
                    sign_key: crate::state::SETTINGS.read(|s| s.sign_key),
                });
            }
            CardAction::Nothing
        }
        _ => CardAction::Nothing,
    });

    match action {
        CardAction::Nothing => {}
        CardAction::EmptyGroups => {
            global_state.reset_solve(false).await;
            let error = get_translation(TranslationKey::EMPTY_GROUPS_ERROR);
            global_state
                .ui
                .update(|u| u.error_text = Some(error.as_str().into()));
        }
        CardAction::SendSolve(packet) => {
            let session_id = match &packet {
                crate::structs::TimerPacketInner::Solve { session_id, .. } => {
                    Some(session_id.clone())
                }
                _ => None,
            };
            // sent again after a Wi-Fi drop: the server knows the attempt by its session id, and
            // answers a copy it already has with "already entered", which drops it here
            let resp = show_sending_when_slow(
                global_state,
                crate::ws::request_resending::<SolveConfirmPacket>(
                    packet,
                    Duration::from_millis(crate::consts::WS_RESEND_TIMEOUT_MS),
                ),
            )
            .await;
            // the solve may have been reset meanwhile (e.g. competitor reset hold)
            let same_attempt = global_state
                .solve
                .read(|s| session_id.is_some() && s.session_id == session_id);
            let resp = match resp {
                Ok(resp) => resp,
                Err(e) if same_attempt => return global_state.show_api_error(e).await,
                Err(e) => return log::warn!("Solve error for a reset attempt: {:?}", e.error),
            };
            log::warn!("solve_resp: {resp:?}");

            if !same_attempt {
                return;
            }
            global_state.reset_solve(true).await;

            let (first, second) = split_after_two_words(&resp.message).unwrap_or(("Solve", "sent"));
            show_message(global_state, (first.into(), second.into()), 3000).await;
        }
        // an error like any other: submit (or the judge's card) dismisses it
        CardAction::SameCards => {
            let mut error = crate::structs::MessageText::default();
            _ = write!(
                error,
                "{} {}",
                get_translation(TranslationKey::CARDS_CANNOT_BE_THE_SAME_HEADER),
                get_translation(TranslationKey::CARDS_CANNOT_BE_THE_SAME_FOOTER),
            );
            global_state.ui.update(|u| u.error_text = Some(error));
        }
    }
}

/// Waits for a request of the tap that submits an attempt, showing "Sending..." once it takes
/// longer than [`SENDING_SHOW_AFTER_MS`](crate::consts::SENDING_SHOW_AFTER_MS): a slow answer (a
/// reconnect, up to 30 s) then doesn't look like a missed tap, and a normal one doesn't flash.
/// [`handle_card`] hides it again once the card is handled.
async fn show_sending_when_slow<F: core::future::Future>(
    global_state: &GlobalState,
    request: F,
) -> F::Output {
    let mut request = core::pin::pin!(request);
    let show_after = Timer::after_millis(crate::consts::SENDING_SHOW_AFTER_MS);
    match select(request.as_mut(), show_after).await {
        Either::First(out) => out,
        Either::Second(()) => {
            global_state.ui.update(|u| u.sending = true);
            request.await
        }
    }
}

async fn show_message(
    global_state: &GlobalState,
    message: (crate::structs::DisplayText, crate::structs::DisplayText),
    ms: u64,
) {
    global_state.ui.update(|u| u.custom_message = Some(message));
    Timer::after_millis(ms).await;
    global_state.ui.update(|u| u.custom_message = None);
}

/// `"a b c d"` -> `("a b", "c d")`; `None` for a single word.
fn split_after_two_words(msg: &str) -> Option<(&str, &str)> {
    let first = msg.find(' ')?;
    Some(match msg[first + 1..].find(' ') {
        Some(second) => (&msg[..first + 1 + second], &msg[first + 2 + second..]),
        None => (msg, ""),
    })
}

#[cfg(feature = "v4")]
async fn beep_card_scan(
    buzzer: &mut esp_hal::ledc::channel::Channel<'static, esp_hal::ledc::LowSpeed>,
    sound_test: bool,
) {
    if crate::state::SETTINGS.read(|s| s.sound_enabled) || sound_test {
        use esp_hal::ledc::channel::ChannelIFace;
        const BEEP_DUTY_PERCENT: u8 = 50;
        const BEEP_DURATION_MS: u64 = 100;

        let volume: f32 = match crate::state::SETTINGS.read(|s| s.buzzer_volume) {
            0 => 0.0,
            v => 0.55 + (v - 1) as f32 * (0.25 / 23.0),
        };
        let volume = volume * volume * volume * volume;
        _ = buzzer.set_duty((BEEP_DUTY_PERCENT as f32 * volume) as u8);
        Timer::after_millis(BEEP_DURATION_MS).await;
        _ = buzzer.set_duty(0);
    }
}
