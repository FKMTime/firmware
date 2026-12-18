//! Host tests for firmware modules that don't depend on esp-hal.
//! Run: `cargo +stable test --target $(rustc +stable -vV | sed -n 's/host: //p')`
//! (the firmware's .cargo/config.toml would otherwise select the riscv target).
//! `old_structs.rs` is the pre-bounded packet definition, kept to check wire compatibility.
extern crate alloc;

#[path = "../../src/utils/battery.rs"]
pub mod battery;
#[path = "../../src/utils/bounded.rs"]
pub mod bounded;
#[path = "../../src/utils/lcd_text.rs"]
pub mod lcd_text;
#[path = "../../src/utils/oled_ui.rs"]
pub mod oled_ui;
#[path = "../../src/utils/ring_log.rs"]
pub mod ring_log;
#[path = "../../src/utils/stackmat.rs"]
pub mod stackmat;
#[path = "../../src/utils/text.rs"]
pub mod text;
pub mod utils {
    pub use crate::{bounded, phone, text};
}
#[path = "../../src/bluetooth/codec.rs"]
pub mod ble_codec;
#[path = "../../src/utils/live_header.rs"]
pub mod live_header;
#[path = "../../src/utils/live_send.rs"]
pub mod live_send;
#[path = "old_structs.rs"]
pub mod old_structs;
#[path = "../../src/utils/phone.rs"]
pub mod phone;
#[path = "../../src/structs.rs"]
pub mod structs;
#[path = "../../src/utils/trust.rs"]
pub mod trust;

#[cfg(test)]
mod phone_tests {
    use crate::phone::*;

    /// `02`, then `01` to `20`: the first test vector of the phone-as-card README.
    fn counting_key() -> [u8; PUBLIC_KEY_LEN] {
        core::array::from_fn(|i| if i == 0 { 0x02 } else { i as u8 })
    }

    #[test]
    fn phone_id_matches_the_app() {
        assert_eq!(phone_id(&counting_key()), 0xCF8B_F8B2_8AB0_7BCE);
        assert_eq!(phone_id(&counting_key()), 14955320433328552910);

        let mut zeros = [0; PUBLIC_KEY_LEN];
        zeros[0] = 0x02;
        // the hash starts with 52, the top bit makes it D2
        assert_eq!(phone_id(&zeros), 0xD23B_A5A7_EC93_62DB);
        assert_eq!(phone_id(&zeros), 15148883912237998811);
    }

    #[test]
    fn select_answers() {
        assert_eq!(
            SELECT,
            [
                0x00, 0xA4, 0x04, 0x00, 0x08, 0xF0, 0x46, 0x4B, 0x4D, 0x54, 0x49, 0x4D, 0x45, 0x00
            ]
        );

        let mut v1 = vec![0x01, 0x00];
        v1.extend_from_slice(&counting_key());
        v1.extend_from_slice(&[0x90, 0x00]);
        assert_eq!(v1.len(), 37);
        assert_eq!(
            parse_select(&v1),
            SelectAnswer::V1 {
                flags: 0,
                public_key: counting_key()
            }
        );

        assert_eq!(parse_select(&[0x6A, 0x82]), SelectAnswer::NotFound);
        assert_eq!(parse_select(&[0x90, 0x00]), SelectAnswer::Other);
        assert_eq!(parse_select(&[]), SelectAnswer::Other);
        // another version, a short key, a failed status
        v1[0] = 0x02;
        assert_eq!(parse_select(&v1), SelectAnswer::Other);
        v1[0] = 0x01;
        assert_eq!(parse_select(&v1[1..]), SelectAnswer::Other);
        let len = v1.len();
        v1[len - 2] = 0x6F;
        assert_eq!(parse_select(&v1), SelectAnswer::Other);
    }

    #[test]
    fn sign_command_matches_the_app() {
        let nonce = core::array::from_fn(|i| 0x10 + i as u8);
        assert_eq!(
            sign_command(0x2A, &nonce),
            [
                0x80, 0x53, 0x00, 0x00, 0x14, 0x00, 0x00, 0x00, 0x2A, 0x10, 0x11, 0x12, 0x13, 0x14,
                0x15, 0x16, 0x17, 0x18, 0x19, 0x1A, 0x1B, 0x1C, 0x1D, 0x1E, 0x1F, 0x00
            ]
        );
    }

    #[test]
    fn sign_answers() {
        let mut answer: Vec<u8> = (0..64).collect();
        answer.extend_from_slice(&[0x90, 0x00]);
        let signature: [u8; SIGNATURE_LEN] = core::array::from_fn(|i| i as u8);
        assert_eq!(parse_sign(&answer), Some(signature));

        assert_eq!(parse_sign(&[0x69, 0x85]), None);
        assert_eq!(parse_sign(&[0x67, 0x00]), None);
        assert_eq!(parse_sign(&answer[1..]), None); // 63 bytes
    }

    #[test]
    fn hex() {
        assert_eq!(Hex(&[0x01, 0xAB, 0x00]).to_string(), "01AB00");
        assert_eq!(Hex(&[]).to_string(), "");
    }
}

#[cfg(test)]
mod trust_tests {
    use crate::trust::*;

    const KEY: u32 = 0x1234_5678;

    #[test]
    fn our_signature_trusts_and_confirms_a_pending_key() {
        assert_eq!(
            decide(Signature::Ours, KEY, true),
            Trust::Trusted {
                confirms_pending: true
            }
        );
        assert_eq!(
            decide(Signature::Ours, KEY, false),
            Trust::Trusted {
                confirms_pending: false
            }
        );
    }

    #[test]
    fn another_key_while_pending_keeps_waiting_for_approval() {
        // submit, the link drops, the reconnect is signed with the server's old key: the key
        // the admin is about to accept must survive
        assert_eq!(decide(Signature::Other, KEY, true), Trust::AwaitingApproval);
    }

    #[test]
    fn another_key_after_acceptance_is_a_trust_failure() {
        assert_eq!(decide(Signature::Other, KEY, false), Trust::Untrusted);
    }

    #[test]
    fn no_signature_is_never_trusted_and_keeps_the_key() {
        for (key, pending) in [(KEY, true), (KEY, false), (0, false)] {
            assert_eq!(decide(Signature::Missing, key, pending), Trust::Unsigned);
        }
    }

    #[test]
    fn without_a_key_nothing_is_trusted() {
        // a server signing with the all-zero key proves nothing about a station that has no key
        assert_eq!(decide(Signature::Ours, 0, false), Trust::NoKey);
        assert_eq!(decide(Signature::Other, 0, false), Trust::NoKey);
    }

    #[test]
    fn a_pending_key_not_confirmed_on_this_connection_counts_as_not_added() {
        assert!(awaiting_approval(true, false));
        assert!(!awaiting_approval(true, true)); // right after the submit, or confirmed
        assert!(!awaiting_approval(false, false));
    }

    #[test]
    fn settings_pushed_while_waiting_trigger_a_new_handshake() {
        // the first settings of a connection come with it: reconnecting then would loop
        assert!(!recheck_on_settings(true, false, true));
        // a later push (the approval changes the device list) re-checks the signature
        assert!(recheck_on_settings(true, false, false));
        assert!(!recheck_on_settings(true, true, false));
        assert!(!recheck_on_settings(false, false, false));
    }

    /// The whole reported sequence, as the station sees it.
    #[test]
    fn approval_after_a_reconnect_ends_trusted() {
        let (key, mut pending) = (KEY, true); // submit created it
        // reconnect before approval: the server signs with the old key
        assert_eq!(
            decide(Signature::Other, key, pending),
            Trust::AwaitingApproval
        );
        let trusted = false;
        assert!(!recheck_on_settings(pending, trusted, true));
        // the admin accepts: the settings push makes the station reconnect
        assert!(recheck_on_settings(pending, trusted, false));
        // the new handshake is signed with the accepted key
        let trust = decide(Signature::Ours, key, pending);
        assert_eq!(
            trust,
            Trust::Trusted {
                confirms_pending: true
            }
        );
        pending = false;
        // from now on another key is a real failure
        assert_eq!(decide(Signature::Other, key, pending), Trust::Untrusted);
    }
}

#[cfg(test)]
mod live_send_tests {
    use crate::live_send::*;

    #[test]
    fn active_sends_every_second() {
        assert!(!should_send(true, false, 999, false));
        assert!(should_send(true, false, 1000, false));
    }

    #[test]
    fn idle_sends_keep_alive_every_5_s() {
        for ms in [1000, 2000, 4999] {
            assert!(!should_send(false, false, ms, false));
        }
        assert!(should_send(false, false, 5000, false));
        // a never-sent station sends at once
        assert!(should_send(false, false, u64::MAX, false));
    }

    #[test]
    fn idle_logs_still_go_every_second() {
        assert!(!should_send(false, true, 999, false));
        assert!(should_send(false, true, 1000, false));
    }

    #[test]
    fn change_sends_at_once_but_rate_limited() {
        for (active, has_logs) in [(false, false), (true, false), (false, true), (true, true)] {
            assert!(!should_send(active, has_logs, 0, true));
            assert!(!should_send(active, has_logs, 99, true));
            assert!(should_send(active, has_logs, 100, true));
            assert!(should_send(active, has_logs, 400, true));
        }
    }

    #[test]
    fn flapping_change_is_capped_at_10_per_second() {
        // a change on every 10 ms tick for 1 s
        let (mut last, mut sent) = (None::<u64>, 0);
        for now in (0..1000).step_by(10) {
            let since = last.map_or(u64::MAX, |l| now - l);
            if should_send(false, false, since, true) {
                last = Some(now);
                sent += 1;
            }
        }
        assert_eq!(sent, 10);
    }
}

#[cfg(test)]
mod live_header_tests {
    use crate::live_header::*;

    fn header(timer_running: bool, inspection_running: bool) -> LogsHeader<'static> {
        LogsHeader {
            current_time: Some(12_345),
            inspection_time: None,
            competitor: Some(7),
            group_id: Some("333-r1-g2"),
            session_id: Some("0b6a7d2e-1f4c-4f7e-9b1a-2c3d4e5f6a7b"),
            timer_running,
            inspection_running,
            rssi: None,
            penalty: None,
        }
    }

    /// A batch with no log lines, written over stale bytes like the reused buffer half.
    fn header_only(header: &LogsHeader) -> [u8; HEADER_LEN] {
        let mut batch = [0xAA; HEADER_LEN];
        init_batch(&mut batch);
        write_header(&mut batch, header);
        batch
    }

    #[test]
    fn header_only_batch_layout() {
        let batch = header_only(&header(true, false));
        assert_eq!(batch.len(), 100);
        assert_eq!(&batch[..2], b"L\x00");
        assert_eq!(batch[2..10], 12_345u64.to_be_bytes());
        assert_eq!(batch[10..18], u64::MAX.to_be_bytes());
        assert_eq!(batch[18..26], 7u64.to_be_bytes());
        assert_eq!(&batch[26..35], b"333-r1-g2");
        assert!(batch[35..46].iter().all(|&b| b == 0));
        assert_eq!(&batch[46..82], b"0b6a7d2e-1f4c-4f7e-9b1a-2c3d4e5f6a7b");
        assert_eq!(&batch[82..84], b"LV");
        assert_eq!(batch[84], 1);
        assert_eq!(batch[85], 0b01);
        assert!(batch[86..].iter().all(|&b| b == 0));
    }

    #[test]
    fn flags_follow_running_state() {
        for (timer, inspection, flags) in [
            (false, false, 0b00),
            (true, false, 0b01),
            (false, true, 0b10),
            (true, true, 0b11),
        ] {
            assert_eq!(header_only(&header(timer, inspection))[85], flags);
        }
    }

    #[test]
    fn empty_state_is_none_and_zeroes() {
        let batch = header_only(&LogsHeader {
            current_time: None,
            inspection_time: None,
            competitor: None,
            group_id: None,
            session_id: None,
            timer_running: false,
            inspection_running: false,
            rssi: None,
            penalty: None,
        });
        for field in [2..10, 10..18, 18..26] {
            assert_eq!(batch[field], u64::MAX.to_be_bytes());
        }
        assert!(batch[26..82].iter().all(|&b| b == 0));
        assert_eq!(&batch[82..86], b"LV\x01\x00");
        assert_eq!(batch[RSSI_OFFSET], 0);
    }

    #[test]
    fn rssi_is_written_at_86_as_twos_complement() {
        let batch = header_only(&LogsHeader {
            rssi: Some(-67),
            ..header(true, false)
        });
        assert_eq!(RSSI_OFFSET, 86);
        assert_eq!(batch[86], 0xBD);
        assert_eq!(batch[86] as i8, -67);
        // the block the connector checks is unchanged, so older connectors still accept it
        assert_eq!(&batch[82..86], b"LV\x01\x01");
        assert!(batch[87..].iter().all(|&b| b == 0));
    }

    #[test]
    fn rssi_extremes_round_trip() {
        for rssi in [-1i8, -30, -90, -127, i8::MIN] {
            let batch = header_only(&LogsHeader {
                rssi: Some(rssi),
                ..header(false, false)
            });
            assert_eq!(batch[86] as i8, rssi);
        }
    }

    #[test]
    fn unknown_or_non_negative_rssi_writes_zero() {
        for rssi in [None, Some(0), Some(1), Some(i8::MAX)] {
            let batch = header_only(&LogsHeader {
                rssi,
                ..header(false, false)
            });
            assert_eq!(batch[86], 0, "rssi {rssi:?}");
            assert_eq!(&batch[82..86], b"LV\x01\x00");
            assert!(batch[87..].iter().all(|&b| b == 0));
        }
    }

    #[test]
    fn penalty_is_written_at_87_with_its_flag() {
        for (penalty, byte) in [(0i8, 0x00u8), (2, 0x02), (4, 0x04), (16, 0x10), (-1, 0xFF)] {
            let batch = header_only(&LogsHeader {
                penalty: Some(penalty),
                ..header(false, false)
            });
            assert_eq!(PENALTY_OFFSET, 87);
            assert_eq!(batch[87], byte, "penalty {penalty}");
            assert_eq!(batch[87] as i8, penalty);
            assert_eq!(batch[85], FLAG_PENALTY, "penalty {penalty}");
            // the block the connector checks is unchanged, so older connectors still accept it
            assert_eq!(&batch[82..85], b"LV\x01");
            assert!(batch[88..].iter().all(|&b| b == 0));
        }
    }

    #[test]
    fn no_penalty_picked_leaves_the_flag_clear() {
        let batch = header_only(&header(true, false));
        assert_eq!(batch[85] & FLAG_PENALTY, 0);
        assert_eq!(batch[87], 0);
    }

    #[test]
    fn penalty_flag_keeps_the_running_flags() {
        let batch = header_only(&LogsHeader {
            penalty: Some(2),
            ..header(false, true)
        });
        assert_eq!(batch[85], FLAG_INSPECTION_RUNNING | FLAG_PENALTY);
    }

    #[test]
    fn header_keeps_truncated_flag_and_log_lines() {
        let mut batch = [0u8; HEADER_LEN + 4];
        init_batch(&mut batch);
        batch[1] = 0x01; // set by the logger when the half filled up
        batch[HEADER_LEN..].copy_from_slice(&[0, 2, b'I', b' ']);
        write_header(&mut batch, &header(false, true));
        assert_eq!(&batch[..2], b"L\x01");
        assert_eq!(batch[85], 0b10);
        assert_eq!(batch[HEADER_LEN..], [0, 2, b'I', b' ']);
    }

    #[test]
    fn oversized_ids_are_left_empty() {
        let long = "x".repeat(37);
        let batch = header_only(&LogsHeader {
            group_id: Some(&long[..21]),
            session_id: Some(&long),
            ..header(false, false)
        });
        assert!(batch[26..82].iter().all(|&b| b == 0));
        assert_eq!(&batch[82..84], b"LV");
    }
}

#[cfg(test)]
mod ble_tests {
    use crate::ble_codec::*;

    #[test]
    fn bond_round_trip() {
        for random in [false, true] {
            let buf = encode_bond([9, 8, 7, 6, 5, 4], [3; 16], 2, random);
            assert_eq!(
                decode_bond(&buf),
                Some(([9, 8, 7, 6, 5, 4], [3; 16], 2, random)),
            );
        }
    }

    #[test]
    fn static_identity_uses_ble_byte_order_and_static_bits() {
        assert_eq!(
            static_address_from_mac([0xb0, 0x81, 0x84, 0xfe, 0x7e, 0x9c]),
            [0x9c, 0x7e, 0xfe, 0x84, 0x81, 0xf0],
        );
        for first in [0x00, 0x40, 0x80, 0xc0] {
            let addr = static_address_from_mac([first, 1, 2, 3, 4, 5]);
            assert_eq!(addr[5] & 0xc0, 0xc0);
            assert_eq!(&addr[..5], &[5, 4, 3, 2, 1]);
        }
    }

    #[test]
    fn rejects_bad_bonds() {
        assert_eq!(decode_bond(&[]), None);
        assert_eq!(decode_bond(&[0; 32]), None); // old format: re-pair
        assert_eq!(decode_bond(&[0; 23]), None); // missing address type
        let mut buf = [0u8; BOND_LEN];
        buf[22] = 3; // unknown security level
        assert_eq!(decode_bond(&buf), None);
        buf[22] = 1;
        buf[23] = 2; // unknown address type
        assert_eq!(decode_bond(&buf), None);
    }

    #[test]
    fn parses_device_names() {
        // flags, then complete local name
        let adv = [
            2, 0x01, 0x06, 9, 0x09, b'F', b'K', b'M', b'D', b'-', b'1', b'2', b'3',
        ];
        assert_eq!(parse_device_name(&adv), Some("FKMD-123"));
        assert!(is_fkm_display("FKMD-123"));
        assert!(!is_fkm_display("Phone"));
        // shortened name ending exactly at the buffer end
        assert_eq!(parse_device_name(&[3, 0x08, b'a', b'b']), Some("ab"));
        // no name, zero length, truncated, empty, invalid utf8
        assert_eq!(parse_device_name(&[2, 0x01, 0x06]), None);
        assert_eq!(parse_device_name(&[0, 0x09, b'a']), None);
        assert_eq!(parse_device_name(&[5, 0x09, b'a']), None);
        assert_eq!(parse_device_name(&[]), None);
        assert_eq!(parse_device_name(&[2, 0x09, 0xff]), None);
        // never panics on arbitrary input
        for n in 0..=255u8 {
            let junk = [n, n.wrapping_mul(7), 0x09, n, 1, 0x08];
            let _ = parse_device_name(&junk);
        }
    }
}

#[cfg(test)]
mod tests {
    use crate::{old_structs as old, structs as new};
    use serde_json::{Value, from_str, to_string};

    // every variant the firmware sends or receives, with realistic values
    const PACKETS: &[&str] = &[
        r#"{"tag":12,"data":{"solve":{"solve_time":12345,"penalty":-1,"competitor_id":7,"judge_id":9,"timestamp":1700000000,"session_id":"0b6a7d2e-1f4c-4f7e-9b1a-2c3d4e5f6a7b","delegate":false,"inspection_time":8000,"group_id":"333-r1-g2","sign_key":42}}}"#,
        r#"{"data":{"card_info_request":{"card_id":123,"is_competitor":true,"sign_key":5}}}"#,
        r#"{"data":{"card_info_request":{"card_id":123,"is_competitor":false,"attendance_device":true,"sign_key":5}}}"#,
        r#"{"data":{"battery":{"level":87.5,"voltage":3.91}}}"#,
        r#"{"data":{"battery":{"level":null,"voltage":null}}}"#,
        r#"{"data":{"add":{"firmware":"STATION","sign_key":77}}}"#,
        r#"{"tag":3,"data":{"card_info_response":{"card_id":1,"display":"Jan Kowalski","country_iso2":"PL","can_compete":true,"possible_groups":[{"groupId":"333-r1","name":"3x3 R1","secondaryText":null,"useInspection":true,"limit":600000},{"groupId":"222","name":"2x2","secondaryText":"Group B","useInspection":false,"limit":null}]}}}"#,
        r#"{"tag":4,"data":{"solve_confirm":{"competitor_id":1,"session_id":"0b6a7d2e-1f4c-4f7e-9b1a-2c3d4e5f6a7b","message":"Solve saved: 12.34"}}}"#,
        r#"{"tag":5,"data":{"api_error":{"error":"Competitor not found","should_reset_time":true}}}"#,
        r#"{"data":{"delegate_response":{"should_scan_cards":true,"solve_time":1000,"penalty":2}}}"#,
        r#"{"data":{"custom_message":{"line1":"Hello","line2":"World"}}}"#,
        r#"{"data":{"start_update":{"version":"D1700000000","build_time":0,"size":1234567,"crc":99,"firmware":"STATION"}}}"#,
        r#"{"data":{"device_settings":{"added":true,"locales":[{"locale":"pl","translations":[{"key":"A","translation":"Zażółć \"gęślą\""}]}],"default_locale":"en","fkm_token":1,"secure_rfid":false,"auto_setup":true,"sound_enabled":true}}}"#,
        r#"{"data":{"epoch_time":{"current_epoch":1700000000}}}"#,
        r#"{"data":{"set_device_settings":{"volume":5}}}"#,
        r#"{"data":"attendance_marked"}"#,
        r#"{"data":"dump_crash_log"}"#,
    ];

    #[test]
    fn same_json_as_before() {
        for json in PACKETS {
            let o: old::TimerPacket = from_str(json).unwrap_or_else(|e| panic!("old {json}: {e}"));
            let n: new::TimerPacket = from_str(json).unwrap_or_else(|e| panic!("new {json}: {e}"));
            let (os, ns) = (to_string(&o).unwrap(), to_string(&n).unwrap());
            assert_eq!(os, ns, "serialization differs for {json}");
            assert_eq!(
                from_str::<Value>(&ns).unwrap(),
                from_str::<Value>(json).unwrap()
            );
        }
    }

    #[test]
    fn oversized_input_is_truncated_not_rejected() {
        let long = "x".repeat(500);
        let json =
            format!(r#"{{"data":{{"api_error":{{"error":"{long}","should_reset_time":false}}}}}}"#);
        let n: new::TimerPacket = from_str(&json).unwrap();
        let new::TimerPacketInner::ApiError(e) = n.data else {
            panic!()
        };
        assert_eq!(e.error.len(), 128);

        let groups = (0..20)
            .map(|i| format!(r#"{{"groupId":"g{i}","name":"n","secondaryText":null,"useInspection":true,"limit":null}}"#))
            .collect::<Vec<_>>()
            .join(",");
        let json = format!(
            r#"{{"data":{{"card_info_response":{{"card_id":1,"display":"d","country_iso2":"pl","can_compete":true,"possible_groups":[{groups}]}}}}}}"#
        );
        let n: new::TimerPacket = from_str(&json).unwrap();
        let new::TimerPacketInner::CardInfoResponse(r) = n.data else {
            panic!()
        };
        assert_eq!(r.possible_groups.len(), new::MAX_POSSIBLE_GROUPS);
    }

    #[test]
    fn max_penalty_is_optional_and_round_trips() {
        let groups = |extra: &str| {
            format!(
                r#"{{"data":{{"card_info_response":{{"card_id":1,"display":"d","country_iso2":"pl","can_compete":true,"possible_groups":[{{"groupId":"clock-r1-g1","name":"Clock R1","secondaryText":null,"useInspection":true,"limit":null{extra}}}]}}}}}}"#
            )
        };
        let parse = |json: &str| {
            let n: new::TimerPacket = from_str(json).unwrap();
            let new::TimerPacketInner::CardInfoResponse(r) = n.data else {
                panic!()
            };
            r.possible_groups[0].clone()
        };

        let json = groups(r#","maxPenalty":14"#);
        let g = parse(&json);
        assert_eq!(g.max_penalty, Some(14));
        assert_eq!(
            from_str::<Value>(&to_string(&g).unwrap()).unwrap()["maxPenalty"],
            14
        );

        assert_eq!(parse(&groups("")).max_penalty, None);
        // older firmware still reads a group that carries the field
        let o: old::TimerPacket = from_str(&json).unwrap();
        let old::TimerPacketInner::CardInfoResponse(r) = o.data else {
            panic!()
        };
        assert_eq!(r.possible_groups.len(), 1);
    }

    #[test]
    fn device_settings_volume_is_optional_and_round_trips() {
        let settings = |extra: &str| {
            format!(
                r#"{{"data":{{"device_settings":{{"added":true,"locales":[],"default_locale":"en","fkm_token":1,"secure_rfid":false,"auto_setup":false,"sound_enabled":false{extra}}}}}}}"#
            )
        };
        let volume = |json: &str| {
            let n: new::TimerPacket = from_str(json).unwrap();
            let new::TimerPacketInner::DeviceSettings { volume, .. } = n.data else {
                panic!()
            };
            volume
        };

        let json = settings(r#","volume":0"#);
        assert_eq!(volume(&json), Some(0));
        let n: new::TimerPacket = from_str(&json).unwrap();
        assert_eq!(
            from_str::<Value>(&to_string(&n).unwrap()).unwrap()["data"]["device_settings"]["volume"],
            0
        );

        assert_eq!(volume(&settings("")), None);
        // older firmware still reads settings that carry the field
        let o: old::TimerPacket = from_str(&json).unwrap();
        assert!(matches!(
            o.data,
            old::TimerPacketInner::DeviceSettings { .. }
        ));
    }
}

/// Outgoing packets are serialized with serde-json-core on the device; it must produce the
/// same bytes serde_json did.
#[cfg(test)]
mod outgoing_json {
    use crate::structs::{TimerPacket, TimerPacketInner};

    fn same(p: &TimerPacket) {
        let mut buf = [0u8; 1024];
        let n = serde_json_core::to_slice(p, &mut buf).expect("serde-json-core");
        assert_eq!(
            core::str::from_utf8(&buf[..n]).unwrap(),
            serde_json::to_string(p).unwrap()
        );
    }

    #[test]
    fn identical_to_serde_json() {
        let packets = [
            TimerPacketInner::Solve {
                solve_time: 12345,
                penalty: -1,
                competitor_id: 7,
                judge_id: 9,
                timestamp: 1_700_000_000,
                session_id: "0b6a7d2e-1f4c-4f7e-9b1a-2c3d4e5f6a7b".into(),
                delegate: false,
                inspection_time: 8000,
                group_id: "333-r1-g2 \"q\" \\ ż".into(),
                sign_key: u32::MAX,
            },
            TimerPacketInner::CardInfoRequest {
                card_id: u64::MAX,
                is_competitor: true,
                attendance_device: None,
                sign_key: 5,
                phone: None,
            },
            TimerPacketInner::CardInfoRequest {
                card_id: 1,
                is_competitor: false,
                attendance_device: Some(true),
                sign_key: 5,
                phone: Some(super::phone_packet::proof()),
            },
            TimerPacketInner::Battery {
                level: Some(87.5),
                voltage: Some(3.91),
            },
            TimerPacketInner::Battery {
                level: Some(0.1),
                voltage: Some(4.123456789),
            },
            TimerPacketInner::Battery {
                level: Some(100.0),
                voltage: Some(1e-7),
            },
            TimerPacketInner::Battery {
                level: None,
                voltage: None,
            },
            TimerPacketInner::Add {
                firmware: "STATION".into(),
                sign_key: 77,
            },
        ];
        for data in packets {
            same(&TimerPacket {
                tag: None,
                data: data.clone(),
            });
            same(&TimerPacket {
                tag: Some(u64::MAX),
                data,
            });
        }
    }
}

/// A phone tap's proof, as the connector reads it: every field an array of bytes.
#[cfg(test)]
mod phone_packet {
    use crate::structs::{PhoneProof, TimerPacket, TimerPacketInner};

    pub fn proof() -> PhoneProof {
        let mut public_key = [0xab; 33];
        public_key[0] = 0x02;
        PhoneProof {
            public_key,
            nonce: [0x01; 16],
            signature: core::array::from_fn(|i| i as u8),
        }
    }

    #[test]
    fn card_info_request_carries_the_proof() {
        let packet = TimerPacket {
            tag: Some(11),
            data: TimerPacketInner::CardInfoRequest {
                card_id: 42,
                is_competitor: true,
                attendance_device: None,
                sign_key: 0,
                phone: Some(proof()),
            },
        };
        let mut buf = [0u8; 1024];
        let n = serde_json_core::to_slice(&packet, &mut buf).unwrap();
        let json: serde_json::Value = serde_json::from_slice(&buf[..n]).unwrap();

        let mut public_key = vec![0x02];
        public_key.extend([0xab; 32]);
        assert_eq!(
            json,
            serde_json::json!({"tag": 11, "data": {"card_info_request": {
                "card_id": 42, "is_competitor": true, "sign_key": 0,
                "phone": {
                    "public_key": public_key,
                    "nonce": vec![1u8; 16],
                    "signature": (0..64).collect::<Vec<u8>>(),
                },
            }}})
        );
    }

    #[test]
    fn a_card_sends_no_phone() {
        let packet = TimerPacket {
            tag: None,
            data: TimerPacketInner::CardInfoRequest {
                card_id: 42,
                is_competitor: true,
                attendance_device: None,
                sign_key: 0,
                phone: None,
            },
        };
        let json = serde_json::to_string(&packet).unwrap();
        assert!(!json.contains("phone"), "{json}");
    }
}

/// Card mode packets (SPEC-015): the exact JSON the server and the station exchange.
#[cfg(test)]
mod card_mode_packets {
    use crate::structs::{AssignCardResponsePacket, FromPacket, TimerPacket, TimerPacketInner};
    use serde_json::{Value, from_str, to_string};

    const MODE: &str = r#"{"data":{"card_assign_mode":{"enabled":true,"line1":"Assign card to","line2":"Tobin Ashgrove","lease_s":90}}}"#;
    const MODE_OFF: &str =
        r#"{"data":{"card_assign_mode":{"enabled":false,"line1":"","line2":"","lease_s":0}}}"#;
    const REQUEST: &str = r#"{"tag":7,"data":{"assign_card_request":{"card_id":3735928559,"signed":true,"sign_key":123}}}"#;
    const RESPONSE: &str = r#"{"tag":7,"data":{"assign_card_response":{"line1":"Card assigned","line2":"Tobin Ashgrove"}}}"#;
    const ERROR: &str = r#"{"tag":7,"data":{"api_error":{"error":"Card is not signed","should_reset_time":false}}}"#;

    fn round_trip(json: &str) -> TimerPacket {
        let p: TimerPacket = from_str(json).unwrap_or_else(|e| panic!("{json}: {e}"));
        assert_eq!(
            from_str::<Value>(&to_string(&p).unwrap()).unwrap(),
            from_str::<Value>(json).unwrap(),
            "round trip of {json}"
        );
        p
    }

    #[test]
    fn card_assign_mode_parses() {
        let TimerPacketInner::CardAssignMode {
            enabled,
            line1,
            line2,
            lease_s,
        } = round_trip(MODE).data
        else {
            panic!()
        };
        assert!(enabled);
        assert_eq!(
            (line1.as_str(), line2.as_str(), lease_s),
            ("Assign card to", "Tobin Ashgrove", 90)
        );
        assert!(round_trip(MODE).tag.is_none());

        let TimerPacketInner::CardAssignMode { enabled, .. } = round_trip(MODE_OFF).data else {
            panic!()
        };
        assert!(!enabled);
    }

    #[test]
    fn assign_card_request_is_sent_as_the_contract_says() {
        let p = TimerPacket {
            tag: Some(7),
            data: TimerPacketInner::AssignCardRequest {
                card_id: 0xDEAD_BEEF,
                signed: true,
                sign_key: 123,
            },
        };
        // the device serializes with serde-json-core
        let mut buf = [0u8; 256];
        let n = serde_json_core::to_slice(&p, &mut buf).unwrap();
        assert_eq!(core::str::from_utf8(&buf[..n]).unwrap(), REQUEST);
        round_trip(REQUEST);
    }

    #[test]
    fn assign_card_answer_is_the_response_or_an_api_error() {
        let ok = AssignCardResponsePacket::from_packet(round_trip(RESPONSE)).unwrap();
        assert_eq!(
            (ok.line1.as_str(), ok.line2.as_str()),
            ("Card assigned", "Tobin Ashgrove")
        );

        let err = AssignCardResponsePacket::from_packet(round_trip(ERROR)).unwrap_err();
        assert_eq!(err.error.as_str(), "Card is not signed");

        // any other answer is not taken for a success
        assert!(AssignCardResponsePacket::from_packet(round_trip(MODE)).is_err());
    }

    #[test]
    fn long_lines_are_truncated_not_rejected() {
        let long = "x".repeat(300);
        let json = format!(
            r#"{{"data":{{"card_assign_mode":{{"enabled":true,"line1":"{long}","line2":"b","lease_s":90}}}}}}"#
        );
        let p: TimerPacket = from_str(&json).unwrap();
        let TimerPacketInner::CardAssignMode { line1, .. } = p.data else {
            panic!()
        };
        assert_eq!(line1.len(), 64);
    }
}
