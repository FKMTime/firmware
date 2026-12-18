use crate::utils::{
    bounded::{BoundedString, CappedVec},
    phone::{NONCE_LEN, PUBLIC_KEY_LEN, SIGNATURE_LEN},
};
use alloc::{string::String, vec::Vec};
use serde::{Deserialize, Serialize};

// Caps for server-provided text; longer input is truncated, never grows the heap.
pub type SessionId = BoundedString<36>; // uuid
pub type GroupId = BoundedString<48>;
pub type ShortText = BoundedString<32>;
pub type DisplayText = BoundedString<64>;
pub type MessageText = BoundedString<128>;
pub type VersionText = BoundedString<32>;
pub type FirmwareText = BoundedString<16>;
pub type LocaleCode = BoundedString<8>;
pub const MAX_POSSIBLE_GROUPS: usize = 8;
pub const MAX_BLE_DEVICES: usize = 8;

#[cfg(feature = "v3")]
pub const CONFIG_MENU_ITEMS: [&str; 6] = [
    "Reset Settings",
    "BT Display",
    "Sign Cards",
    "Un-Sign Cards",
    "Error Log",
    "Exit",
];
#[cfg(feature = "v4")]
pub const CONFIG_MENU_ITEMS: [&str; 7] = [
    "Reset Settings",
    "BT Display",
    "Sign Cards",
    "Un-Sign Cards",
    "Buzzer Volume",
    "Error Log",
    "Exit",
];

#[derive(Clone, Debug, PartialEq, Hash)]
pub struct BleDisplayDevice {
    pub name: ShortText,
    pub addr: [u8; 6],
    pub random_address: bool,
}

#[derive(Deserialize, Debug)]
pub struct ConnSettings {
    pub mdns: bool,
    pub ws_url: Option<String>,
}

impl Default for ConnSettings {
    fn default() -> Self {
        Self {
            mdns: true,
            ws_url: None,
        }
    }
}

#[derive(Serialize, Deserialize, Debug, Clone)]
pub struct TimerPacket {
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tag: Option<u64>,
    pub data: TimerPacketInner,
}

#[derive(Serialize, Deserialize, Debug, Clone)]
#[serde(rename_all = "snake_case")]
pub enum TimerPacketInner {
    StartUpdate {
        version: VersionText,
        build_time: u64, // NOT USED
        size: u32,
        crc: u32,
        firmware: FirmwareText,
    },
    Solve {
        solve_time: u64,
        penalty: i64,
        competitor_id: u64,
        judge_id: u64,
        timestamp: u64,
        session_id: SessionId,
        delegate: bool,
        inspection_time: i64,
        group_id: GroupId,
        sign_key: u32,
    },
    SolveConfirm(SolveConfirmPacket),
    DelegateResponse(DelegateResponsePacket),
    ApiError(ApiError),
    CustomMessage {
        line1: DisplayText,
        line2: DisplayText,
    },

    CardInfoRequest {
        card_id: u64,
        is_competitor: bool,

        #[serde(skip_serializing_if = "Option::is_none")]
        attendance_device: Option<bool>,

        sign_key: u32,

        /// Sent when a phone is tapped instead of a card.
        #[serde(default, skip_deserializing, skip_serializing_if = "Option::is_none")]
        phone: Option<PhoneProof>,
    },
    CardInfoResponse(CardInfoResponsePacket),
    AttendanceMarked,
    DeviceSettings {
        added: bool,
        // shortcut: translations are parsed into heap Vecs, then copied into the fixed
        // table (rare packet); a streaming DeserializeSeed would avoid the transient alloc
        locales: Vec<TranslationLocale>,
        default_locale: LocaleCode,
        fkm_token: i32,
        secure_rfid: bool,
        auto_setup: bool,
        sound_enabled: bool,
        /// Buzzer volume the server set for every station; `None` (or a server that doesn't
        /// send it) keeps the volume from the station's menu.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        volume: Option<u8>,
    },
    Battery {
        level: Option<f64>,
        voltage: Option<f64>,
    },
    Add {
        firmware: FirmwareText,
        sign_key: u32,
    },
    EpochTime {
        current_epoch: u64,
    },
    SetDeviceSettings {
        volume: Option<u8>,
    },
    DumpCrashLog,

    /// Card mode (the station is the panel's card reader, SPEC-015). `enabled` enters it (only
    /// from waiting for a competitor) or updates the lines; `false` leaves it. The station
    /// leaves it on its own after `lease_s` seconds without another one.
    CardAssignMode {
        enabled: bool,
        line1: DisplayText,
        line2: DisplayText,
        lease_s: u32,
    },
    /// A card tapped in card mode, to be assigned to the person the panel picked.
    AssignCardRequest {
        card_id: u64,
        /// The server may accept the card: secure RFID is off, or the card carries this
        /// competition's signature (it had it already, or this tap signed it). `false` only with
        /// secure RFID on when signing failed; the server answers with an error.
        signed: bool,
        sign_key: u32,
    },
    AssignCardResponse(AssignCardResponsePacket),
}

/// What a tapped phone proved it holds its key with: sent as arrays of bytes.
#[derive(Serialize, Debug, Clone)]
pub struct PhoneProof {
    #[serde(serialize_with = "byte_array")]
    pub public_key: [u8; PUBLIC_KEY_LEN],
    #[serde(serialize_with = "byte_array")]
    pub nonce: [u8; NONCE_LEN],
    #[serde(serialize_with = "byte_array")]
    pub signature: [u8; SIGNATURE_LEN],
}

/// serde derives arrays only up to 32 elements
fn byte_array<S: serde::Serializer, const N: usize>(
    bytes: &[u8; N],
    s: S,
) -> Result<S::Ok, S::Error> {
    bytes.as_slice().serialize(s)
}

#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct TranslationLocale {
    pub locale: String,
    pub translations: Vec<TranslationRecord>,
}

#[derive(Debug, Serialize, Deserialize, Clone)]
pub struct TranslationRecord {
    pub key: String,
    pub translation: String,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct CardInfoResponsePacket {
    pub card_id: u64,
    pub display: DisplayText,
    pub country_iso2: LocaleCode,
    pub can_compete: bool,
    pub possible_groups: CappedVec<PossibleGroup, MAX_POSSIBLE_GROUPS>,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Hash)]
#[serde(rename_all = "camelCase")]
pub struct PossibleGroup {
    pub group_id: GroupId,
    pub name: ShortText,
    pub secondary_text: Option<ShortText>,
    pub use_inspection: bool,
    pub limit: Option<u64>,
    /// Highest time penalty for the event, in seconds; `None` from backends that don't send it.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_penalty: Option<u8>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct SolveConfirmPacket {
    pub competitor_id: u64,
    pub session_id: SessionId,
    pub message: MessageText,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct DelegateResponsePacket {
    pub should_scan_cards: bool,

    #[serde(skip_serializing_if = "Option::is_none")]
    pub solve_time: Option<u64>,

    #[serde(skip_serializing_if = "Option::is_none")]
    pub penalty: Option<i64>,
}

/// The server's answer to an assigned card, shown for a moment in card mode.
#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct AssignCardResponsePacket {
    pub line1: DisplayText,
    pub line2: DisplayText,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct ApiError {
    pub error: MessageText,
    pub should_reset_time: bool,
}

// impls are written out per type on purpose: a shared by-value `from_inner` helper cost
// ~11 KB of flash (each impl got its own drop glue for the whole packet enum)
pub trait FromPacket: Sized {
    fn from_packet(packet: TimerPacket) -> Result<Self, ApiError>;
}

impl FromPacket for CardInfoResponsePacket {
    fn from_packet(packet: TimerPacket) -> Result<Self, ApiError> {
        match packet.data {
            TimerPacketInner::CardInfoResponse(card_info_response_packet) => {
                Ok(card_info_response_packet)
            }
            TimerPacketInner::ApiError(api_error) => Err(api_error),
            _ => Err(ApiError {
                error: "Wrong response type!".into(),
                should_reset_time: false,
            }),
        }
    }
}

impl FromPacket for SolveConfirmPacket {
    fn from_packet(packet: TimerPacket) -> Result<Self, ApiError> {
        match packet.data {
            TimerPacketInner::SolveConfirm(solve_confirm_packet) => Ok(solve_confirm_packet),
            TimerPacketInner::ApiError(api_error) => Err(api_error),
            _ => Err(ApiError {
                error: "Wrong response type!".into(),
                should_reset_time: false,
            }),
        }
    }
}

impl FromPacket for DelegateResponsePacket {
    fn from_packet(packet: TimerPacket) -> Result<Self, ApiError> {
        match packet.data {
            TimerPacketInner::DelegateResponse(delegate_response_packet) => {
                Ok(delegate_response_packet)
            }
            TimerPacketInner::ApiError(api_error) => Err(api_error),
            _ => Err(ApiError {
                error: "Wrong response type!".into(),
                should_reset_time: false,
            }),
        }
    }
}

impl FromPacket for AssignCardResponsePacket {
    fn from_packet(packet: TimerPacket) -> Result<Self, ApiError> {
        match packet.data {
            TimerPacketInner::AssignCardResponse(assign_card_response_packet) => {
                Ok(assign_card_response_packet)
            }
            TimerPacketInner::ApiError(api_error) => Err(api_error),
            _ => Err(ApiError {
                error: "Wrong response type!".into(),
                should_reset_time: false,
            }),
        }
    }
}
