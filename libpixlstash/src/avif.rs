//! AVIF, decoded by libavif as Pillow 13.0.0's AVIF plugin decodes it.
//!
//! `native/avif_shim.c` makes the libavif calls Pillow's `_avif.c` makes,
//! against the libavif, dav1d and libyuv `native/build.py` builds as
//! Pillow's wheels build them. This module adds what Pillow's Python side
//! does: its size check, the EXIF orientation it writes from the file's
//! rotation and mirror boxes, and `convert("RGB")` from RGBA or grey.
//!
//! Pillow does not turn the pixels: it puts the orientation from the boxes
//! in the EXIF, and the backend's `exif_transposed` turns the picture. The
//! orientation this module reports is the one that turn uses.

use std::ffi::{CStr, c_char, c_int, c_void};
use std::ptr;

use crate::decode::{DecodeError, large_decode, with_capacity};
use crate::exif::{Metadata, exif_orientation_equals};
use crate::image::{Image, check_size};

/// `pxs_avif_info` in the shim.
#[repr(C)]
struct Info {
    width: u32,
    height: u32,
    channels: u32,
    orientation: u32,
    exif: *const u8,
    exif_len: usize,
    xmp: *const u8,
    xmp_len: usize,
}

unsafe extern "C" {
    fn pxs_avif_open(
        data: *const u8,
        len: usize,
        threads: c_int,
        out: *mut *mut c_void,
        info: *mut Info,
        err: *mut c_char,
        err_len: usize,
    ) -> c_int;
    fn pxs_avif_decode(
        handle: *mut c_void,
        pixels: *mut u8,
        len: usize,
        info: *const Info,
        err: *mut c_char,
        err_len: usize,
    ) -> c_int;
    fn pxs_avif_close(handle: *mut c_void);
}

/// libavif's `AVIF_RESULT_OUT_OF_MEMORY`.
const RESULT_OUT_OF_MEMORY: c_int = 26;

/// A parsed file, closed when dropped.
struct Decoder(*mut c_void);

impl Decoder {
    /// Decode the frame into `pixels`, which has room for `len` bytes.
    fn decode(
        &mut self,
        pixels: &mut Vec<u8>,
        len: usize,
        info: &Info,
        err: &mut [c_char],
    ) -> c_int {
        debug_assert!(pixels.capacity() >= len);
        // SAFETY: a live handle; room for `len` bytes, which the shim checks
        // is the frame's size before it writes any.
        unsafe {
            pxs_avif_decode(
                self.0,
                pixels.as_mut_ptr(),
                len.min(pixels.capacity()),
                info,
                err.as_mut_ptr(),
                err.len(),
            )
        }
    }
}

impl Drop for Decoder {
    fn drop(&mut self) {
        // SAFETY: a handle pxs_avif_open gave, closed once.
        unsafe { pxs_avif_close(self.0) }
    }
}

/// Decode `data`, a file Pillow's AVIF plugin accepts, to the RGB pixels
/// `convert("RGB")` gives and the orientation the backend turns them by.
///
/// # Errors
///
/// [`DecodeError::Image`] for a picture over Pillow's pixel limit,
/// [`DecodeError::OutOfMemory`] when libavif or this module cannot allocate,
/// and [`DecodeError::Corrupt`] for anything libavif refuses, and for EXIF
/// Pillow's plugin cannot load, which makes it refuse the file.
pub(crate) fn decode(data: &[u8]) -> Result<(Image, u16), DecodeError> {
    let mut err = [0 as c_char; 256];
    let mut info = Info {
        width: 0,
        height: 0,
        channels: 0,
        orientation: 1,
        exif: ptr::null(),
        exif_len: 0,
        xmp: ptr::null(),
        xmp_len: 0,
    };
    let mut handle = ptr::null_mut();
    // One thread: threads go across pictures, not inside one. The pixels
    // are the same.
    // SAFETY: `data` outlives the decoder, which is dropped before this
    // returns; `info`, `handle` and `err` are live places of the right size.
    let result = unsafe {
        pxs_avif_open(
            data.as_ptr(),
            data.len(),
            1,
            &mut handle,
            &mut info,
            err.as_mut_ptr(),
            err.len(),
        )
    };
    if result != 0 {
        return Err(error(result, &err));
    }
    let mut decoder = Decoder(handle);
    // The metadata borrows the decoder, and decoding takes it mutably, as
    // it may replace that memory: the compiler refuses any use of it after.
    // SAFETY: the shim's pointers are null or point into the decoder's
    // image, alive until the decoder is closed or decodes.
    let (exif, xmp) = unsafe {
        (
            bytes(&decoder, info.exif, info.exif_len),
            bytes(&decoder, info.xmp, info.xmp_len),
        )
    };
    let orientation = orientation(exif, xmp, info.orientation as u16)?;
    let (width, height) = (info.width as usize, info.height as usize);
    check_size(width, height)?;
    let channels = info.channels as usize;
    let len = width * height * channels;
    // dav1d's planes (up to 16 bits a sample) and the pixels, twice.
    let _large = large_decode(
        width
            .saturating_mul(height)
            .saturating_mul(6 + 2 * channels),
    );
    let mut pixels = with_capacity(len)?;
    let result = decoder.decode(&mut pixels, len, &info, &mut err);
    if result != 0 {
        return Err(error(result, &err));
    }
    // SAFETY: the shim wrote every byte.
    unsafe { pixels.set_len(len) };
    drop(decoder);
    let rgb = match channels {
        3 => pixels,
        4 => {
            let mut rgb = with_capacity(width * height * 3)?;
            for p in pixels.chunks_exact(4) {
                rgb.extend_from_slice(&p[..3]);
            }
            rgb
        }
        _ => {
            let mut rgb = with_capacity(width * height * 3)?;
            for &v in &pixels {
                rgb.extend_from_slice(&[v, v, v]);
            }
            rgb
        }
    };
    Ok((Image::new(width, height, 3, rgb)?, orientation))
}

/// The orientation `exif_transposed` reads after Pillow's plugin opens the
/// file. With EXIF, the plugin writes the boxes' orientation into it unless
/// it holds that already; without, it makes EXIF for any orientation but 1.
/// Where it leaves the EXIF as it was, or makes none, Pillow's usual rules
/// read it, and the XMP after it.
fn orientation(exif: &[u8], xmp: &[u8], boxes: u16) -> Result<u16, DecodeError> {
    let xmp = (!xmp.is_empty()).then(|| xmp.to_vec());
    if exif.is_empty() {
        if boxes != 1 {
            return Ok(boxes);
        }
        return Ok(Metadata {
            xmp,
            ..Metadata::default()
        }
        .orientation());
    }
    match exif_orientation_equals(exif, boxes) {
        Err(()) => Err(DecodeError::Corrupt(
            "EXIF that Pillow's AVIF plugin cannot load".into(),
        )),
        Ok(false) => Ok(boxes),
        Ok(true) => Ok(Metadata {
            exif: Some(exif.to_vec()),
            xmp,
            ..Metadata::default()
        }
        .orientation()),
    }
}

/// # Safety
///
/// `data` is null, or points to `len` readable bytes that `_owner` holds
/// for as long as it is borrowed.
unsafe fn bytes(_owner: &Decoder, data: *const u8, len: usize) -> &[u8] {
    if data.is_null() || len == 0 {
        &[]
    } else {
        // SAFETY: as the caller promises.
        unsafe { std::slice::from_raw_parts(data, len) }
    }
}

fn error(result: c_int, err: &[c_char]) -> DecodeError {
    // SAFETY: the shim writes a NUL-terminated message with snprintf, and
    // the buffer starts zeroed.
    let message = unsafe { CStr::from_ptr(err.as_ptr()) }
        .to_string_lossy()
        .into_owned();
    if result == RESULT_OUT_OF_MEMORY {
        DecodeError::OutOfMemory(message)
    } else {
        DecodeError::Corrupt(message)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_orientation_follows_pillows_avif_plugin() {
        let exif_6 = b"II*\0\x08\0\0\0\x01\0\x12\x01\x03\0\x01\0\0\0\x06\0\0\0\0\0\0\0";
        let exif_none = b"II*\0\x08\0\0\0\0\0\0\0\0\0";
        let xmp_3 = b"<x tiff:Orientation=\"3\"/>";
        // No EXIF: the boxes, else the XMP.
        assert_eq!(orientation(b"", xmp_3, 6).unwrap(), 6);
        assert_eq!(orientation(b"", xmp_3, 1).unwrap(), 3);
        // EXIF that disagrees with the boxes is overwritten by them.
        assert_eq!(orientation(exif_6, xmp_3, 1).unwrap(), 1);
        assert_eq!(orientation(exif_6, b"", 8).unwrap(), 8);
        // EXIF with no orientation and boxes of 1: kept, so the XMP counts.
        assert_eq!(orientation(exif_none, xmp_3, 1).unwrap(), 3);
        assert_eq!(orientation(exif_6, b"", 6).unwrap(), 6);
        // EXIF Pillow cannot load fails the file.
        assert!(orientation(b"not exif", b"", 1).is_err());
        assert!(orientation(b"II+\0\x08\0\0\0", b"", 1).is_err());
    }
}
