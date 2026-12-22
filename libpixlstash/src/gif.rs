//! A GIF's first frame, as Pillow's `Image.open(...).convert("RGB")` gives it.
//!
//! Pillow's GIF reader (`GifImagePlugin.py` and `libImaging/GifDecode.c`)
//! decides every pixel, so this follows it step by step rather than using a
//! general GIF decoder:
//!
//! - The canvas is the logical screen, grown to hold the first frame if the
//!   frame reaches past it. Pixels the frame does not cover are index 0, or
//!   the frame's transparent index when it has one.
//! - A palette that is the grey ramp (entry `i` is `(i, i, i)` for every
//!   entry) is no palette. An index is looked up in the local palette, or
//!   else the global one, or else is its own grey. An index past the end of
//!   the palette is black.
//! - The LZW decoder stops as soon as the frame's last row is filled. An end
//!   code before that makes Pillow read the next 64 KiB of the file and go
//!   on decoding; with no more file, the picture is truncated. A code past
//!   the table is a broken data stream.
//!
//! Animated GIFs reach the backend's video path, which reads them with
//! OpenCV. [`is_animated`] tells the two apart without decoding pixels.

use crate::Image;
use crate::decode::{DecodeError, large_decode, with_capacity};
use crate::image::check_size;

/// The largest LZW table, as `GIFTABLE` in Pillow.
const TABLE: usize = 4096;
/// The longest code, in bits.
const MAX_CODE_BITS: u32 = 12;
/// How much of the file Pillow hands its decoder at a time
/// (`ImageFile.decodermaxblock`).
const READ_BLOCK: usize = 65536;

/// Whether `data` starts like a GIF.
pub fn sniff(data: &[u8]) -> bool {
    data.starts_with(b"GIF87a") || data.starts_with(b"GIF89a")
}

fn corrupt(message: impl Into<String>) -> DecodeError {
    DecodeError::Corrupt(message.into())
}

fn truncated() -> DecodeError {
    corrupt("image file is truncated")
}

/// A cursor over the file, read as Pillow's file object reads it: a read
/// past the end gives what is there.
struct Reader<'a> {
    data: &'a [u8],
    at: usize,
}

impl<'a> Reader<'a> {
    fn byte(&mut self) -> Option<u8> {
        let b = *self.data.get(self.at)?;
        self.at += 1;
        Some(b)
    }

    /// Up to `n` bytes; fewer at the end of the file.
    fn read(&mut self, n: usize) -> &'a [u8] {
        let start = self.at.min(self.data.len());
        let end = start.saturating_add(n).min(self.data.len());
        self.at = end;
        &self.data[start..end]
    }

    /// Pillow's `data()`: a length byte and that many bytes, or `None` at a
    /// zero length or the end of the file. An empty read is `None` too, as
    /// it is false in Python's loops.
    fn block(&mut self) -> Option<&'a [u8]> {
        let len = self.byte()?;
        if len == 0 {
            return None;
        }
        let block = self.read(usize::from(len));
        (!block.is_empty()).then_some(block)
    }
}

/// Whether a palette is Pillow's "not needed": entry `i` is `(i, i, i)`.
fn is_grey_ramp(palette: &[u8]) -> bool {
    palette
        .chunks_exact(3)
        .enumerate()
        .all(|(i, p)| usize::from(p[0]) == i && p[0] == p[1] && p[1] == p[2])
}

/// A palette of `3 << bits` bytes as Pillow reads it. A length that is not a
/// whole number of entries fails in `_is_palette_needed`.
fn palette<'a>(r: &mut Reader<'a>, flags: u8) -> Result<&'a [u8], DecodeError> {
    let p = r.read(3usize << ((flags & 7) + 1));
    if !p.len().is_multiple_of(3) {
        return Err(truncated());
    }
    Ok(p)
}

/// Read an extension after its `!`, as Pillow's frame loop does, and give
/// the transparent index a graphic control extension sets. Pillow reads an
/// application extension's loop count only before the first frame.
fn extension(r: &mut Reader<'_>, first_frame: bool) -> Result<Option<u8>, DecodeError> {
    let label = r.byte().ok_or_else(truncated)?;
    let mut block = r.block();
    let mut transparency = None;
    match label {
        0xF9 => {
            if let Some(block) = block {
                // Pillow reads the delay at bytes 1 and 2, and the index at
                // byte 3 when the flag is set.
                if block.len() < 3 || (block[0] & 1 != 0 && block.len() < 4) {
                    return Err(corrupt("a graphic control extension is too short"));
                }
                if block[0] & 1 != 0 {
                    transparency = Some(block[3]);
                }
            }
        }
        // A comment reads its own blocks to the end and nothing more.
        0xFE => {
            while block.is_some() {
                block = r.block();
            }
            return Ok(None);
        }
        0xFF if first_frame && block.is_some_and(|b| b.starts_with(b"NETSCAPE2.0")) => {
            r.block();
        }
        _ => {}
    }
    // Every other extension then reads blocks until an empty one, even when
    // its first block was already the empty one.
    while r.block().is_some() {}
    Ok(transparency)
}

/// What Pillow learns from the file before the first frame's pixels.
struct FirstFrame<'a> {
    /// The canvas, grown to hold the frame.
    width: usize,
    height: usize,
    /// The frame's place on the canvas.
    x0: usize,
    y0: usize,
    frame_width: usize,
    frame_height: usize,
    interlaced: bool,
    transparency: Option<u8>,
    /// `None` for mode `L`.
    palette: Option<&'a [u8]>,
    /// The LZW minimum code size.
    bits: u8,
    /// Where the frame's data sub-blocks start.
    data_at: usize,
}

fn first_frame(data: &[u8]) -> Result<FirstFrame<'_>, DecodeError> {
    let mut r = Reader { data, at: 0 };
    let header = r.read(13);
    if !sniff(header) {
        return Err(DecodeError::Format);
    }
    if header.len() < 13 {
        return Err(truncated());
    }
    let screen_width = usize::from(u16::from_le_bytes([header[6], header[7]]));
    let screen_height = usize::from(u16::from_le_bytes([header[8], header[9]]));
    // Image.open checks the logical screen before anything is decoded.
    check_size(screen_width, screen_height)?;
    let flags = header[10];
    let mut global = None;
    if flags & 0x80 != 0 {
        let p = palette(&mut r, flags)?;
        if !is_grey_ramp(p) {
            global = Some(p);
        }
    }

    let mut transparency = None;
    loop {
        match r.byte() {
            // No image before the trailer or the end of the file.
            None | Some(b';') => return Err(corrupt("image not found in GIF frame")),
            Some(b'!') => {
                if let Some(index) = extension(&mut r, true)? {
                    transparency = Some(index);
                }
            }
            Some(b',') => {
                let d = r.read(9);
                if d.len() < 9 {
                    return Err(truncated());
                }
                let field = |i: usize| usize::from(u16::from_le_bytes([d[i], d[i + 1]]));
                let (x0, y0, frame_width, frame_height) = (field(0), field(2), field(4), field(6));
                let flags = d[8];
                let mut frame_palette = global;
                if flags & 0x80 != 0 {
                    let local = palette(&mut r, flags)?;
                    // A grey-ramp local palette makes the frame mode L, but
                    // Pillow still gives the image the global palette, and
                    // putting a palette on an L image makes it P. So the
                    // global palette colours it.
                    if !is_grey_ramp(local) {
                        frame_palette = Some(local);
                    }
                }
                let bits = r.byte().ok_or_else(truncated)?;
                let width = screen_width.max(x0 + frame_width);
                let height = screen_height.max(y0 + frame_height);
                check_size(width, height)?;
                return Ok(FirstFrame {
                    width,
                    height,
                    x0,
                    y0,
                    frame_width,
                    frame_height,
                    interlaced: flags & 0x40 != 0,
                    transparency,
                    palette: frame_palette,
                    bits,
                    data_at: r.at,
                });
            }
            // Anything else between blocks is passed over, one byte at a
            // time, as Pillow's loop does.
            Some(_) => {}
        }
    }
}

/// Decode a GIF's first frame to RGB, as Pillow does.
///
/// # Errors
///
/// [`DecodeError::Format`] for anything but a GIF, [`DecodeError::Image`]
/// over the pixel limit, [`DecodeError::Corrupt`] for a damaged or truncated
/// file, and [`DecodeError::OutOfMemory`].
pub fn decode(data: &[u8]) -> Result<Image, DecodeError> {
    let frame = first_frame(data)?;
    let (width, height) = (frame.width, frame.height);
    if frame.frame_width == 0 || frame.frame_height == 0 {
        // Pillow's decoder is given an empty tile and refuses it.
        return Err(corrupt("the first frame is empty"));
    }
    // The logical screen may be far larger than the frame: Pillow draws the
    // frame on a canvas of the screen's size, and so does this.
    let _large = large_decode(width * height * 4);
    let mut indices = with_capacity(width * height)?;
    indices.resize(width * height, frame.transparency.unwrap_or(0));
    lzw(&frame, &data[frame.data_at..], &mut indices)?;

    let mut rgb = with_capacity(width * height * 3)?;
    match frame.palette {
        Some(palette) => {
            let mut lookup = [[0u8; 3]; 256];
            for (entry, p) in lookup.iter_mut().zip(palette.chunks_exact(3)) {
                *entry = [p[0], p[1], p[2]];
            }
            rgb.extend(indices.iter().flat_map(|&i| lookup[usize::from(i)]));
        }
        None => rgb.extend(indices.iter().flat_map(|&i| [i, i, i])),
    }
    Ok(Image::new(width, height, 3, rgb)?)
}

/// Writes a frame's indices row by row, in Pillow's interlaced order.
struct Writer<'a> {
    canvas: &'a mut [u8],
    stride: usize,
    x0: usize,
    y0: usize,
    width: usize,
    height: usize,
    transparency: Option<u8>,
    x: usize,
    y: usize,
    step: usize,
    /// 1 to 3 for an interlaced frame's later passes, 0 for the last pass.
    pass: u8,
}

impl Writer<'_> {
    /// Write one index; `true` once the frame's last row is filled.
    fn put(&mut self, v: u8) -> bool {
        // Pillow leaves the canvas alone where the frame is transparent; the
        // canvas was filled with that index already.
        if Some(v) != self.transparency {
            self.canvas[(self.y0 + self.y) * self.stride + self.x0 + self.x] = v;
        }
        self.x += 1;
        if self.x < self.width {
            return false;
        }
        // Pillow's NEWLINE.
        self.x = 0;
        self.y += self.step;
        while self.y >= self.height {
            match self.pass {
                1 => {
                    self.y = 4;
                    self.pass = 2;
                }
                2 => {
                    self.step = 4;
                    self.y = 2;
                    self.pass = 3;
                }
                3 => {
                    self.step = 2;
                    self.y = 1;
                    self.pass = 0;
                }
                _ => return true,
            }
        }
        false
    }
}

/// Pillow's `ImagingGifDecode`, fed the rest of the file at once.
fn lzw(frame: &FirstFrame<'_>, data: &[u8], canvas: &mut [u8]) -> Result<(), DecodeError> {
    let bits = u32::from(frame.bits);
    if bits > MAX_CODE_BITS {
        return Err(corrupt("the LZW code size is out of range"));
    }
    let clear = 1usize << bits;
    let end = clear + 1;
    let mut table_data = [0u8; TABLE];
    let mut table_link = [0u16; TABLE];
    // A code's string, filled from the right.
    let mut buffer = [0u8; TABLE];
    let mut buffer_index = TABLE;

    let mut next = clear + 2;
    let mut code_size = bits + 1;
    let mut code_mask = (1usize << code_size) - 1;
    // 1: just cleared, 2: expecting the first symbol, 3: decoding.
    let mut state = 2u8;
    let mut last_data = 0u8;
    let mut last_code = 0usize;

    let mut bit_buffer = 0u64;
    let mut bit_count = 0u32;
    let mut block_left = 0usize;
    let mut at = 0usize;
    // Pillow reads the file in blocks and calls the decoder again with the
    // bytes it has not used and the next block. When the decoder stops early,
    // at an end code or a sub-block not yet read whole, and the file has no
    // more, the picture is truncated.
    let mut read = data.len().min(READ_BLOCK);
    let read_more = |read: &mut usize| {
        if *read == data.len() {
            return Err(truncated());
        }
        *read = data.len().min(*read + READ_BLOCK);
        Ok(())
    };

    let mut out = Writer {
        canvas,
        stride: frame.width,
        x0: frame.x0,
        y0: frame.y0,
        width: frame.frame_width,
        height: frame.frame_height,
        transparency: frame.transparency,
        x: 0,
        y: 0,
        step: if frame.interlaced { 8 } else { 1 },
        pass: if frame.interlaced { 1 } else { 0 },
    };

    loop {
        if state == 1 {
            next = clear + 2;
            code_size = bits + 1;
            code_mask = (1 << code_size) - 1;
            buffer_index = TABLE;
            state = 2;
        }
        // The rest of the last code's string, which Pillow returns whole on
        // the turn after its first byte.
        if buffer_index < TABLE {
            let start = buffer_index;
            buffer_index = TABLE;
            for &v in &buffer[start..] {
                if out.put(v) {
                    return Ok(());
                }
            }
            continue;
        }
        while bit_count < code_size {
            if block_left > 0 {
                bit_buffer |= u64::from(data[at]) << bit_count;
                at += 1;
                block_left -= 1;
                bit_count += 8;
            } else {
                // Pillow starts a sub-block only when all of it has been
                // read. An empty one is passed over: the next byte is read as
                // a length, even past the frame's terminator.
                if at >= read || read - at < usize::from(data[at]) + 1 {
                    read_more(&mut read)?;
                    continue;
                }
                block_left = usize::from(data[at]);
                at += 1;
            }
        }
        let c = (bit_buffer as usize) & code_mask;
        bit_buffer >>= code_size;
        bit_count -= code_size;
        if c == clear {
            if state != 2 {
                state = 1;
            }
            continue;
        }
        if c == end {
            // Pillow's decoder returns here, before the frame is full, and
            // is called again in the same state once more of the file is
            // read.
            read_more(&mut read)?;
            continue;
        }
        if state == 2 {
            if c > clear {
                return Err(corrupt("broken data stream"));
            }
            last_data = c as u8;
            last_code = c;
            state = 3;
        } else {
            let this_code = c;
            let mut c = c;
            if c > next {
                return Err(corrupt("broken data stream"));
            }
            if c == next {
                if buffer_index == 0 {
                    return Err(corrupt("broken data stream"));
                }
                buffer_index -= 1;
                buffer[buffer_index] = last_data;
                c = last_code;
            }
            while c >= clear {
                if buffer_index == 0 || c >= TABLE {
                    return Err(corrupt("broken data stream"));
                }
                buffer_index -= 1;
                buffer[buffer_index] = table_data[c];
                c = usize::from(table_link[c]);
            }
            last_data = c as u8;
            if next < TABLE {
                table_data[next] = c as u8;
                table_link[next] = last_code as u16;
                if next == code_mask && code_size < MAX_CODE_BITS {
                    code_size += 1;
                    code_mask = (1 << code_size) - 1;
                }
                next += 1;
            }
            last_code = this_code;
        }
        if out.put(last_data) {
            return Ok(());
        }
    }
}

/// Whether a GIF has a second frame, as Pillow's `is_animated` says. Only
/// the block structure is walked; no pixels are decoded.
///
/// # Errors
///
/// [`DecodeError::Format`] for anything but a GIF, and the errors Pillow's
/// `Image.open` or its look at the second frame would meet. The backend
/// treats a GIF it cannot check as a still.
pub fn is_animated(data: &[u8]) -> Result<bool, DecodeError> {
    let frame = first_frame(data)?;
    let mut r = Reader {
        data,
        at: frame.data_at,
    };
    while r.block().is_some() {}
    loop {
        match r.byte() {
            None | Some(b';') => return Ok(false),
            Some(b'!') => {
                extension(&mut r, false)?;
            }
            Some(b',') => {
                // Pillow reads the second frame's descriptor, palette and
                // code size before it says yes.
                let d = r.read(9);
                if d.len() < 9 {
                    return Err(truncated());
                }
                if d[8] & 0x80 != 0 {
                    palette(&mut r, d[8])?;
                }
                r.byte().ok_or_else(truncated)?;
                return Ok(true);
            }
            Some(_) => {}
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_one_pixel_gif_takes_its_colour_from_the_palette() {
        let mut gif = b"GIF89a\x01\x00\x01\x00\x80\x00\x00".to_vec();
        gif.extend_from_slice(&[0, 0, 0, 10, 20, 30]);
        // One frame; LZW with 2-bit codes: clear, index 1, end.
        gif.extend_from_slice(b",\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02\x4C\x01\x00;");
        let image = decode(&gif).unwrap();
        assert_eq!(image.row(0), [10, 20, 30]);
        assert!(!is_animated(&gif).unwrap());
    }
}
