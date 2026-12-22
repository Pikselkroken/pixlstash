//! A picture's EXIF orientation, read as the backend reads it.
//!
//! The backend turns a picture upright with `exif_transposed`
//! (`pixlstash/utils/image_processing/orientation.py`), which is Pillow's
//! `ImageOps.exif_transpose` plus one rule of its own: when the EXIF block
//! does not parse, the picture is left as stored. So the orientation is:
//!
//! 1. the EXIF block's IFD0 tag 0x0112, when the block parses;
//! 2. else, when there is no block or it has no such tag, the first
//!    `tiff:Orientation` in the XMP, as `Image.getexif` finds it;
//! 3. 1 when the value is not a whole number from 2 to 8, as
//!    `exif_transpose` leaves the picture alone then.
//!
//! The blocks come from where Pillow takes them: JPEG APP1 segments, the PNG
//! `eXIf` chunk and text chunks, and the WebP `EXIF` and `XMP ` chunks.

/// Pillow's `MAX_TEXT_CHUNK`: a compressed PNG text chunk that inflates to
/// more than this is skipped, as the backend's PNG reader skips it.
const MAX_TEXT_CHUNK: usize = 1024 * 1024;

/// Pillow's `MAX_TEXT_MEMORY`: a PNG whose text chunks hold more than this
/// in all is refused.
const MAX_TEXT_MEMORY: usize = 64 * MAX_TEXT_CHUNK;

/// The most inflating one PNG's metadata may cost: the bytes read plus the
/// bytes made, over every compressed chunk. Chunks that fail to inflate cost
/// work but no text, so [`MAX_TEXT_MEMORY`] alone does not bound it. Twice
/// that total leaves room for any file Pillow opens with text in it.
const MAX_INFLATE_WORK: usize = 2 * MAX_TEXT_MEMORY;

pub(crate) const ORIENTATION_TAG: u16 = 0x0112;

/// The metadata blocks a picture carries, as Pillow keeps them in `info`.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub(crate) struct Metadata {
    /// `info["exif"]`: the raw EXIF block, possibly prefixed `Exif\0\0`.
    pub exif: Option<Vec<u8>>,
    /// `info["Raw profile type exif"]`: the hex dump ImageMagick writes into
    /// PNG text.
    pub raw_profile_exif: Option<Vec<u8>>,
    /// `info["XML:com.adobe.xmp"]`: XMP from a PNG text chunk.
    pub xmp_text: Option<Vec<u8>>,
    /// `info["xmp"]`: XMP from a JPEG APP1 segment, a WebP chunk or a PNG
    /// `iTXt` chunk.
    pub xmp: Option<Vec<u8>>,
}

impl Metadata {
    /// The orientation the backend turns this picture by, 1 to 8.
    pub fn orientation(&self) -> u16 {
        let block = match (&self.exif, &self.raw_profile_exif) {
            (Some(exif), _) => Some(exif.clone()),
            (None, Some(profile)) => match raw_profile_to_bytes(profile) {
                Some(bytes) => Some(bytes),
                // `bytes.fromhex` raised: the block does not parse.
                None => return 1,
            },
            (None, None) => None,
        };
        self.orientation_with(block.as_deref())
    }

    /// [`Metadata::orientation`] for this EXIF block.
    fn orientation_with(&self, block: Option<&[u8]>) -> u16 {
        let tag = match block {
            Some(block) => match ifd0_orientation(block) {
                Ok(tag) => tag,
                // The backend leaves a picture whose EXIF does not parse as
                // stored, XMP or not.
                Err(()) => return 1,
            },
            None => None,
        };
        let value = match tag {
            Some(value) => value,
            None => match self.xmp_orientation() {
                Some(value) => Number::Int(i64::from(value)),
                None => return 1,
            },
        };
        value.as_orientation()
    }

    /// The digit after the first `tiff:Orientation="` or `tiff:Orientation>`,
    /// as `Image.getexif` searches for it.
    fn xmp_orientation(&self) -> Option<u8> {
        // getexif reads info["XML:com.adobe.xmp"] when it is not empty, else
        // info["xmp"].
        let xmp = match &self.xmp_text {
            Some(text) if !text.is_empty() => text,
            _ => self.xmp.as_ref()?,
        };
        let needle = b"tiff:Orientation";
        let mut from = 0;
        while let Some(at) = find(&xmp[from..], needle) {
            let rest = &xmp[from + at + needle.len()..];
            let digit_at = match rest {
                [b'=', b'"', ..] => 2,
                [b'>', ..] => 1,
                _ => {
                    from += at + 1;
                    continue;
                }
            };
            match rest.get(digit_at) {
                Some(d) if d.is_ascii_digit() => return Some(d - b'0'),
                _ => from += at + 1,
            }
        }
        None
    }
}

/// A numeric TIFF value, kept as Pillow compares it with the orientations.
#[derive(Debug, Clone, Copy, PartialEq)]
enum Number {
    Int(i64),
    Rational(i64, i64),
    Float(f64),
}

impl Number {
    /// The orientation `exif_transpose` applies for this value: 2 to 8 when
    /// it equals one of them, otherwise 1.
    fn as_orientation(self) -> u16 {
        let whole = match self {
            Number::Int(v) => Some(v),
            Number::Rational(_, 0) => None,
            Number::Rational(n, d) => (n % d == 0).then(|| n / d),
            Number::Float(v) => (v.fract() == 0.0 && v.abs() < 1e18).then_some(v as i64),
        };
        match whole {
            Some(v @ 2..=8) => v as u16,
            _ => 1,
        }
    }
}

/// `bytes.fromhex("".join(text.split("\n")[3:]))`, or `None` where that
/// raises.
fn raw_profile_to_bytes(text: &[u8]) -> Option<Vec<u8>> {
    let mut hex = Vec::new();
    for line in text.split(|&b| b == b'\n').skip(3) {
        hex.extend_from_slice(line);
    }
    // fromhex skips whitespace between bytes, not inside one.
    let mut out = Vec::with_capacity(hex.len() / 2);
    let mut digits = hex.iter().copied().peekable();
    loop {
        while digits.peek().is_some_and(|b| b.is_ascii_whitespace()) {
            digits.next();
        }
        let Some(high) = digits.next() else {
            return Some(out);
        };
        let low = digits.next()?;
        let value = |b: u8| (b as char).to_digit(16);
        out.push((value(high)? * 16 + value(low)?) as u8);
    }
}

/// The orientation tag of IFD0, as Pillow's `Exif.load` reads it: `Ok(None)`
/// when the block parses without one, `Err` where Pillow raises.
fn ifd0_orientation(block: &[u8]) -> Result<Option<Number>, ()> {
    // re.sub(b"^(Exif\x00\x00){1,2}", b"", data)
    let mut data = block;
    for _ in 0..2 {
        match data.strip_prefix(b"Exif\0\0") {
            Some(rest) => data = rest,
            None => break,
        }
    }
    if data.is_empty() {
        return Ok(None);
    }
    let (big, entries) = tiff_ifd0(data)?;
    Ok(entries
        .iter()
        .find(|e| e.tag == ORIENTATION_TAG)
        // The tag is declared to hold one value, so Pillow keeps the first
        // of several. Bytes or text are no number, so no orientation; but
        // the tag is there, so the XMP is not read.
        .map(|e| number(e.kind, &e.value[..e.unit], big).unwrap_or(Number::Int(0))))
}

/// Whether `Image.Exif().load(block).get(0x0112, 1) == value`, as Pillow's
/// AVIF plugin compares the EXIF orientation with the one from the file's
/// boxes. `Err` where `load` raises: after every leading `Exif\0\0`, a
/// block that is not a TIFF header of 8 bytes.
#[cfg(feature = "native")]
pub(crate) fn exif_orientation_equals(block: &[u8], value: u16) -> Result<bool, ()> {
    let mut data = block;
    while let Some(rest) = data.strip_prefix(b"Exif\0\0") {
        data = rest;
    }
    if data.is_empty() {
        return Ok(value == 1);
    }
    let (big, entries) = tiff_ifd0(data)?;
    let value = i64::from(value);
    Ok(match entries.iter().find(|e| e.tag == ORIENTATION_TAG) {
        None => value == 1,
        Some(e) => match number(e.kind, &e.value[..e.unit], big) {
            Some(Number::Int(v)) => v == value,
            // An IFDRational is a Fraction; one with a zero denominator is
            // NaN, equal to nothing.
            Some(Number::Rational(a, b)) => b != 0 && a == value * b,
            Some(Number::Float(f)) => f == value as f64,
            // Bytes or text.
            None => false,
        },
    })
}

/// One entry of a TIFF directory, as Pillow's `ImageFileDirectory_v2`
/// keeps it.
pub(crate) struct Entry<'a> {
    pub tag: u16,
    /// The TIFF field type.
    pub kind: u16,
    /// Bytes per value.
    pub unit: usize,
    /// Every value's bytes, in the file's byte order; never empty.
    pub value: &'a [u8],
}

impl Entry<'_> {
    /// How many values the entry holds.
    pub fn count(&self) -> usize {
        self.value.len() / self.unit
    }

    /// Value `index` as a whole number, for the types Pillow reads as
    /// `int`; `None` for bytes, text, rationals and floats, or past the end.
    /// Read one at a time: a tag can hold millions of values.
    pub fn int(&self, index: usize, big: bool) -> Option<i64> {
        if !matches!(self.kind, 3 | 4 | 6 | 8 | 9 | 13 | 16 | 17) {
            return None;
        }
        let at = index.checked_mul(self.unit)?;
        match number(self.kind, self.value.get(at..at + self.unit)?, big)? {
            Number::Int(v) => Some(v),
            _ => None,
        }
    }
}

/// Whether a TIFF block is big-endian, from its header as Pillow reads it:
/// `Err` where Pillow raises, and for BigTIFF, which it reads but EXIF
/// never is.
pub(crate) fn tiff_byte_order(data: &[u8]) -> Result<bool, ()> {
    match data.get(..4) {
        Some(b"II\x2a\x00") | Some(b"II\x00\x2a") => Ok(false),
        // Pillow takes `MM\0\x2b` for an ordinary TIFF: it looks for the
        // BigTIFF mark in the third byte only.
        Some(b"MM\x00\x2a") | Some(b"MM\x2a\x00") | Some(b"MM\x00\x2b") => Ok(true),
        // `II\x2b\0` is BigTIFF, whose 8-byte first offset is past the 8
        // bytes Pillow reads, so it raises; and anything else is no TIFF.
        _ => Err(()),
    }
}

/// IFD0's entries, as Pillow's `ImageFileDirectory_v2.load` reads them, and
/// whether the block is big-endian. `Err` where Pillow raises.
pub(crate) fn tiff_ifd0(data: &[u8]) -> Result<(bool, Vec<Entry<'_>>), ()> {
    let big = tiff_byte_order(data)?;
    let u16_at = |at: usize| -> Option<u16> {
        let b = data.get(at..at + 2)?;
        Some(if big {
            u16::from_be_bytes([b[0], b[1]])
        } else {
            u16::from_le_bytes([b[0], b[1]])
        })
    };
    let u32_at = |at: usize| -> Option<u32> {
        let b = data.get(at..at + 4)?;
        let b = [b[0], b[1], b[2], b[3]];
        Some(if big {
            u32::from_be_bytes(b)
        } else {
            u32::from_le_bytes(b)
        })
    };
    // The first offset is in the 8-byte header; a shorter block raises.
    let ifd = u32_at(4).ok_or(())? as usize;
    let mut entries: Vec<Entry<'_>> = Vec::new();
    // From here Pillow stops at the first read past the end and keeps the
    // tags it has (`ImageFileDirectory_v2.load` catches the OSError).
    let Some(count) = u16_at(ifd) else {
        return Ok((big, entries));
    };
    // Out-of-line data read so far; Pillow skips a tag that takes it over
    // the block's length.
    let mut total: u64 = 0;
    for i in 0..usize::from(count) {
        let at = ifd + 2 + 12 * i;
        if data.len() < at + 12 {
            break;
        }
        let (Some(tag), Some(kind), Some(n)) = (u16_at(at), u16_at(at + 2), u32_at(at + 4)) else {
            break;
        };
        // The first entry stored for a tag wins.
        if entries.iter().any(|e| e.tag == tag) {
            continue;
        }
        let unit: u64 = match kind {
            1 | 2 | 6 | 7 => 1,
            3 | 8 => 2,
            4 | 9 | 11 | 13 => 4,
            5 | 10 | 12 | 16 | 17 | 18 => 8,
            // Pillow skips an entry of a type it does not know.
            _ => continue,
        };
        let size = unit * u64::from(n);
        let value = if size > 4 {
            total += size;
            if total > data.len() as u64 {
                continue;
            }
            let offset = u32_at(at + 8).unwrap_or(0) as usize;
            // A short read raises, and ends the directory.
            match data.get(offset..offset + size as usize) {
                Some(value) => value,
                None => break,
            }
        } else {
            &data[at + 8..at + 8 + size as usize]
        };
        // An entry with no data (a count of 0) is skipped.
        if value.is_empty() {
            continue;
        }
        entries.push(Entry {
            tag,
            kind,
            unit: unit as usize,
            value,
        });
    }
    Ok((big, entries))
}

/// The orientation a TIFF's own tags give, as Pillow's `TiffImageFile` turns
/// it by when it loads: IFD0's tag, or else the XMP in tag 700.
pub(crate) fn tiff_orientation(data: &[u8], xmp: Option<&[u8]>) -> u16 {
    Metadata {
        xmp: xmp.map(<[u8]>::to_vec),
        ..Metadata::default()
    }
    .orientation_with(Some(data))
}

/// The single value of a TIFF entry, or `None` for a type Pillow does not
/// read as a number (bytes, text).
fn number(kind: u16, b: &[u8], big: bool) -> Option<Number> {
    macro_rules! read {
        ($t:ty, $at:expr) => {{
            let raw = b[$at..$at + size_of::<$t>()].try_into().ok()?;
            if big {
                <$t>::from_be_bytes(raw)
            } else {
                <$t>::from_le_bytes(raw)
            }
        }};
    }
    Some(match kind {
        3 => Number::Int(i64::from(read!(u16, 0))),
        4 | 13 => Number::Int(i64::from(read!(u32, 0))),
        6 => Number::Int(i64::from(b[0] as i8)),
        8 => Number::Int(i64::from(read!(i16, 0))),
        9 => Number::Int(i64::from(read!(i32, 0))),
        16 | 18 => Number::Int(read!(u64, 0) as i64),
        17 => Number::Int(read!(i64, 0)),
        5 => Number::Rational(i64::from(read!(u32, 0)), i64::from(read!(u32, 4))),
        10 => Number::Rational(i64::from(read!(i32, 0)), i64::from(read!(i32, 4))),
        11 => Number::Float(f64::from(read!(f32, 0))),
        12 => Number::Float(read!(f64, 0)),
        _ => return None,
    })
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack.windows(needle.len()).position(|w| w == needle)
}

/// The metadata of a JPEG, from the segments before the first scan, as
/// Pillow's JPEG reader collects it.
pub(crate) fn jpeg_metadata(data: &[u8]) -> Metadata {
    let mut meta = Metadata::default();
    let mut at = 2; // after SOI
    while at + 4 <= data.len() {
        if data[at] != 0xFF {
            break;
        }
        let marker = data[at + 1];
        if marker == 0xFF {
            at += 1; // fill byte
            continue;
        }
        if marker == 0xDA || marker == 0xD9 {
            break; // start of scan, or end of image
        }
        if (0xD0..=0xD8).contains(&marker) || marker == 0x01 {
            at += 2;
            continue;
        }
        let len = usize::from(u16::from_be_bytes([data[at + 2], data[at + 3]]));
        if len < 2 || at + 2 + len > data.len() {
            break;
        }
        let payload = &data[at + 4..at + 2 + len];
        if marker == 0xE1 {
            if payload.starts_with(b"Exif\0\0") {
                // Pillow joins a block split across several segments.
                match &mut meta.exif {
                    Some(exif) => exif.extend_from_slice(&payload[6..]),
                    None => meta.exif = Some(payload.to_vec()),
                }
            } else if let Some(xmp) = payload.strip_prefix(b"http://ns.adobe.com/xap/1.0/\0") {
                meta.xmp = Some(xmp.to_vec());
            }
        }
        at += 2 + len;
    }
    meta
}

/// The metadata of a PNG, from every chunk up to `IEND`, as Pillow and the
/// backend's PNG reader keep it.
///
/// # Errors
///
/// Pillow refuses the file, and so does this, when the text chunks hold
/// more than [`MAX_TEXT_MEMORY`] in all, or an ICC profile does not inflate
/// within [`MAX_TEXT_CHUNK`] or uses an unknown compression method. The
/// pixel decoder skips the profile, as `convert("RGB")` ignores it.
pub(crate) fn png_metadata(data: &[u8]) -> Result<Metadata, String> {
    let mut meta = Metadata::default();
    // Pillow counts the characters of every text value with a key.
    let mut text_memory = 0usize;
    let mut inflater = Inflater::default();
    let mut at = 8; // after the signature
    while at + 8 <= data.len() {
        if text_memory > MAX_TEXT_MEMORY {
            return Err(format!(
                "the text chunks hold more than {MAX_TEXT_MEMORY} characters"
            ));
        }
        let len = u32::from_be_bytes([data[at], data[at + 1], data[at + 2], data[at + 3]]) as usize;
        let kind = &data[at + 4..at + 8];
        let Some(body) = data.get(at + 8..(at + 8).saturating_add(len)) else {
            break;
        };
        match kind {
            b"eXIf" => {
                let mut exif = b"Exif\0\0".to_vec();
                exif.extend_from_slice(body);
                meta.exif = Some(exif);
            }
            b"tEXt" => {
                let (key, value) = split_nul(body);
                if !key.is_empty() {
                    text_memory += value.len();
                }
                if key == b"exif" {
                    meta.exif = Some(value.to_vec());
                } else {
                    set_text(&mut meta, key, value.to_vec());
                }
            }
            b"zTXt" => {
                let (key, rest) = split_nul(body);
                if rest.first().is_some_and(|&m| m != 0) {
                    // Pillow refuses the picture; the pixel decoder will too.
                    break;
                }
                match inflater.inflate(rest.get(1..).unwrap_or(&[]))? {
                    Inflated::Ok(value) => {
                        if !key.is_empty() {
                            text_memory += value.len();
                        }
                        set_text(&mut meta, key, value);
                    }
                    // zlib.error: Pillow keeps the key with no text.
                    Inflated::Corrupt => set_text(&mut meta, key, Vec::new()),
                    // Over the limit: the backend skips the chunk.
                    Inflated::TooLarge => {}
                }
            }
            b"iTXt" => text_memory += itxt(&mut meta, body, &mut inflater)?,
            b"iCCP" => iccp(body, &mut inflater)?,
            b"IEND" => break,
            _ => {}
        }
        at += 12 + len;
    }
    if text_memory > MAX_TEXT_MEMORY {
        return Err(format!(
            "the text chunks hold more than {MAX_TEXT_MEMORY} characters"
        ));
    }
    Ok(meta)
}

/// Check an `iCCP` chunk as Pillow's `chunk_iCCP` reads it.
fn iccp(body: &[u8], inflater: &mut Inflater) -> Result<(), String> {
    // Pillow takes the byte after the first NUL as the method; with no NUL,
    // `find` gives -1 and it takes the first byte.
    let start = body.iter().position(|&b| b == 0).map_or(0, |at| at + 1);
    let Some(&method) = body.get(start) else {
        return Err("the ICC profile chunk is too short".into());
    };
    if method != 0 {
        return Err(format!("unknown compression method {method} in iCCP"));
    }
    match inflater.inflate(&body[start + 1..])? {
        // zlib.error: Pillow keeps no profile.
        Inflated::Ok(_) | Inflated::Corrupt => Ok(()),
        Inflated::TooLarge => Err(format!(
            "the ICC profile inflates to more than {MAX_TEXT_CHUNK} bytes"
        )),
    }
}

/// Read an `iTXt` chunk into `meta`, and return the characters Pillow
/// counts for it.
fn itxt(meta: &mut Metadata, body: &[u8], inflater: &mut Inflater) -> Result<usize, String> {
    let (key, rest) = split_nul(body);
    if rest.len() < 2 || rest.len() == body.len() {
        return Ok(0);
    }
    let (compressed, method, rest) = (rest[0], rest[1], &rest[2..]);
    let mut parts = rest.splitn(3, |&b| b == 0);
    let (Some(lang), Some(translated), Some(value)) = (parts.next(), parts.next(), parts.next())
    else {
        return Ok(0);
    };
    let value = if compressed != 0 {
        if method != 0 {
            return Ok(0);
        }
        match inflater.inflate(value)? {
            Inflated::Ok(value) => value,
            Inflated::Corrupt | Inflated::TooLarge => return Ok(0),
        }
    } else {
        value.to_vec()
    };
    if key == b"XML:com.adobe.xmp" {
        meta.xmp = Some(value.clone());
    }
    if std::str::from_utf8(lang).is_err() || std::str::from_utf8(translated).is_err() {
        return Ok(0);
    }
    let Ok(text) = std::str::from_utf8(&value) else {
        return Ok(0);
    };
    let characters = text.chars().count();
    set_text(meta, key, value);
    Ok(characters)
}

fn set_text(meta: &mut Metadata, key: &[u8], value: Vec<u8>) {
    match key {
        b"XML:com.adobe.xmp" => meta.xmp_text = Some(value),
        b"Raw profile type exif" => meta.raw_profile_exif = Some(value),
        _ => {}
    }
}

fn split_nul(body: &[u8]) -> (&[u8], &[u8]) {
    match body.iter().position(|&b| b == 0) {
        Some(at) => (&body[..at], &body[at + 1..]),
        None => (body, &[]),
    }
}

enum Inflated {
    Ok(Vec<u8>),
    Corrupt,
    TooLarge,
}

/// zlib-inflates chunks of one file, each to at most [`MAX_TEXT_CHUNK`]
/// bytes as Pillow's `_safe_zlib_decompress` does, and all within
/// [`MAX_INFLATE_WORK`].
#[derive(Default)]
struct Inflater {
    spent: usize,
}

impl Inflater {
    fn inflate(&mut self, data: &[u8]) -> Result<Inflated, String> {
        use miniz_oxide::inflate::{TINFLStatus, decompress_to_vec_zlib_with_limit};
        if self.spent > MAX_INFLATE_WORK {
            return Err(format!(
                "the compressed chunks take more than {MAX_INFLATE_WORK} bytes to inflate"
            ));
        }
        let (inflated, made) = match decompress_to_vec_zlib_with_limit(data, MAX_TEXT_CHUNK) {
            Ok(value) => {
                let made = value.len();
                (Inflated::Ok(value), made)
            }
            Err(e) if e.status == TINFLStatus::HasMoreOutput => {
                (Inflated::TooLarge, MAX_TEXT_CHUNK)
            }
            Err(e) => (Inflated::Corrupt, e.output.len()),
        };
        self.spent += data.len() + made;
        Ok(inflated)
    }
}

/// The metadata of a WebP: its `EXIF` and `XMP ` chunks, which libwebp's
/// demuxer finds only in the extended (`VP8X`) layout.
pub(crate) fn webp_metadata(data: &[u8]) -> Metadata {
    let mut meta = Metadata::default();
    if data.get(12..16) != Some(b"VP8X") {
        return meta;
    }
    let mut at = 12;
    while at + 8 <= data.len() {
        let kind = &data[at..at + 4];
        let len =
            u32::from_le_bytes([data[at + 4], data[at + 5], data[at + 6], data[at + 7]]) as usize;
        let Some(body) = data.get(at + 8..(at + 8).saturating_add(len)) else {
            break;
        };
        // The demuxer answers with the first chunk of each kind.
        match kind {
            b"EXIF" if meta.exif.is_none() && !body.is_empty() => meta.exif = Some(body.to_vec()),
            b"XMP " if meta.xmp.is_none() && !body.is_empty() => meta.xmp = Some(body.to_vec()),
            _ => {}
        }
        at += 8 + len + (len & 1);
    }
    meta
}

#[cfg(test)]
mod tests {
    use super::*;

    fn tiff(big: bool, entries: &[(u16, u16, u32, [u8; 4])]) -> Vec<u8> {
        let mut out = if big {
            b"MM\0\x2a".to_vec()
        } else {
            b"II\x2a\0".to_vec()
        };
        let put16 = |out: &mut Vec<u8>, v: u16| {
            out.extend(if big {
                v.to_be_bytes()
            } else {
                v.to_le_bytes()
            })
        };
        let put32 = |out: &mut Vec<u8>, v: u32| {
            out.extend(if big {
                v.to_be_bytes()
            } else {
                v.to_le_bytes()
            })
        };
        put32(&mut out, 8);
        put16(&mut out, entries.len() as u16);
        for &(tag, kind, n, value) in entries {
            put16(&mut out, tag);
            put16(&mut out, kind);
            put32(&mut out, n);
            out.extend(value);
        }
        put32(&mut out, 0);
        out
    }

    fn short(v: u16, big: bool) -> [u8; 4] {
        let b = if big {
            v.to_be_bytes()
        } else {
            v.to_le_bytes()
        };
        [b[0], b[1], 0, 0]
    }

    #[test]
    fn the_exif_tag_is_read_in_both_byte_orders() {
        for big in [false, true] {
            for v in 1..=8 {
                let meta = Metadata {
                    exif: Some(
                        [
                            b"Exif\0\0".as_slice(),
                            &tiff(big, &[(0x0112, 3, 1, short(v, big))]),
                        ]
                        .concat(),
                    ),
                    ..Default::default()
                };
                assert_eq!(meta.orientation(), v);
            }
        }
    }

    #[test]
    fn xmp_is_read_only_when_the_block_has_no_tag() {
        let xmp = Some(b"<x tiff:Orientation=\"6\"/>".to_vec());
        let no_tag = Metadata {
            exif: Some(tiff(false, &[(0x010F, 2, 1, [b'a', 0, 0, 0])])),
            xmp: xmp.clone(),
            ..Default::default()
        };
        assert_eq!(no_tag.orientation(), 6);
        let broken = Metadata {
            exif: Some(b"Exif\0\0junk".to_vec()),
            xmp,
            ..Default::default()
        };
        assert_eq!(broken.orientation(), 1);
    }

    #[test]
    fn values_that_are_not_an_orientation_leave_the_picture_alone() {
        for (kind, n, value) in [
            (3, 1, short(9, false)),
            (1, 1, [6, 0, 0, 0]),
            (7, 1, [6, 0, 0, 0]),
        ] {
            let meta = Metadata {
                exif: Some(tiff(false, &[(0x0112, kind, n, value)])),
                ..Default::default()
            };
            assert_eq!(meta.orientation(), 1, "kind {kind} count {n}");
        }
    }

    #[test]
    fn the_first_entry_and_its_first_value_win_as_in_pillow() {
        let two_values = Metadata {
            exif: Some(tiff(false, &[(0x0112, 3, 2, [6, 0, 3, 0])])),
            ..Default::default()
        };
        assert_eq!(two_values.orientation(), 6);
        let two_entries = Metadata {
            exif: Some(tiff(
                false,
                &[
                    (0x0112, 3, 1, short(5, false)),
                    (0x0112, 3, 1, short(8, false)),
                ],
            )),
            ..Default::default()
        };
        assert_eq!(two_entries.orientation(), 5);
        // An entry with no values is skipped, so the next one counts.
        let empty_first = Metadata {
            exif: Some(tiff(
                false,
                &[(0x0112, 3, 0, [0; 4]), (0x0112, 3, 1, short(8, false))],
            )),
            ..Default::default()
        };
        assert_eq!(empty_first.orientation(), 8);
    }

    #[test]
    fn a_raw_profile_is_hex_after_three_lines() {
        let block = tiff(false, &[(0x0112, 3, 1, short(8, false))]);
        let hex: String = block.iter().map(|b| format!("{b:02x}")).collect();
        let meta = Metadata {
            raw_profile_exif: Some(format!("\nexif\n   {}\n{hex}\n", block.len()).into_bytes()),
            ..Default::default()
        };
        assert_eq!(meta.orientation(), 8);
    }
}
