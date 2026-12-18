//! The phone tap of SPEC-014: the APDUs a station sends an Android phone (the FKMTime HCE app)
//! over ISO-DEP, how it reads the answers, and the phone id that stands in for a card id.

use core::fmt;
use sha2::{Digest, Sha256};

/// SELECT of our AID, `F0` + "FKMTIME", with Le. Always exactly these bytes (iOS needs the AID
/// to match exactly).
pub const SELECT: [u8; 14] = [
    0x00, 0xA4, 0x04, 0x00, 0x08, 0xF0, 0x46, 0x4B, 0x4D, 0x54, 0x49, 0x4D, 0x45, 0x00,
];
pub const PUBLIC_KEY_LEN: usize = 33;
pub const NONCE_LEN: usize = 16;
pub const SIGNATURE_LEN: usize = 64;
/// The protocol version this station speaks.
const VERSION: u8 = 1;

/// What the card answered to [`SELECT`].
#[derive(Debug, PartialEq, Eq)]
pub enum SelectAnswer {
    /// Our app, version 1: flags and the compressed P-256 public key.
    V1 {
        flags: u8,
        public_key: [u8; PUBLIC_KEY_LEN],
    },
    /// `6A 82`: no app for our AID (Android answers that itself), or a card without it.
    NotFound,
    /// Anything else: another version, an error, the test app's custom mode.
    Other,
}

/// Reads the answer to [`SELECT`]: `01 | flags | public key (33) | 90 00`.
pub fn parse_select(answer: &[u8]) -> SelectAnswer {
    if let [VERSION, flags, key @ .., 0x90, 0x00] = answer
        && let Ok(public_key) = key.try_into()
    {
        return SelectAnswer::V1 {
            flags: *flags,
            public_key,
        };
    }
    match answer {
        [0x6A, 0x82] => SelectAnswer::NotFound,
        _ => SelectAnswer::Other,
    }
}

/// SIGN: `80 53 00 00 14 | station id (4, big-endian) | nonce (16) | 00`. The phone signs
/// "FKMTime tap v1" ‖ station id ‖ nonce with its key.
pub fn sign_command(station_id: u32, nonce: &[u8; NONCE_LEN]) -> [u8; 26] {
    let mut apdu = [0; 26];
    apdu[..5].copy_from_slice(&[0x80, 0x53, 0x00, 0x00, 0x14]);
    apdu[5..9].copy_from_slice(&station_id.to_be_bytes());
    apdu[9..25].copy_from_slice(nonce);
    apdu
}

/// The signature `r‖s` from the answer to SIGN, `signature (64) | 90 00`; `None` for an error
/// status (`6700` wrong length, `6985` key not ready, `6D00` unknown instruction) or a wrong length.
pub fn parse_sign(answer: &[u8]) -> Option<[u8; SIGNATURE_LEN]> {
    match answer {
        [signature @ .., 0x90, 0x00] => signature.try_into().ok(),
        _ => None,
    }
}

/// The phone id: the first 8 bytes of SHA-256(public key), big-endian, with the top bit set.
/// Card UIDs are at most 7 bytes, so a phone id never equals one.
pub fn phone_id(public_key: &[u8; PUBLIC_KEY_LEN]) -> u64 {
    let digest = Sha256::digest(public_key);
    let mut first = [0; 8];
    first.copy_from_slice(&digest[..8]);
    u64::from_be_bytes(first) | 1 << 63
}

/// Bytes as upper-case hex without separators, for logs.
pub struct Hex<'a>(pub &'a [u8]);

impl fmt::Display for Hex<'_> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        self.0.iter().try_for_each(|b| write!(f, "{b:02X}"))
    }
}
