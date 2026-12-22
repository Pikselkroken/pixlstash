//! HEIC and HEIF, decoded by libheif as pillow-heif 1.9.0 decodes them.
//!
//! The backend opens these files with pillow-heif's Pillow plugin. This
//! module makes the same libheif calls with the same options, against the
//! same libheif and libde265 (built by `native/build.py`), so the pixels are
//! the same. Then it converts them to RGB as Pillow's `convert("RGB")` does
//! from the mode pillow-heif gives:
//!
//! - RGB as it is; RGBA without its alpha; premultiplied RGBa un-premultiplied
//!   first, as Pillow does;
//! - grey (`L`) copied to the three channels;
//! - grey of 10 or 12 bits, which pillow-heif gives as `I;16`, shifted to
//!   16 bits and clipped at 255, as Pillow converts `I;16`.
//!
//! libheif applies the file's rotation, mirroring and crop. pillow-heif then
//! sets the EXIF orientation to 1 and removes the XMP one, so that Pillow
//! does not turn the picture twice; the orientation this module reports is
//! read after the same edits.
//!
//! A file pillow-heif cannot open is passed on to the next Pillow plugin
//! that accepts it: for the `mif1` and `msf1` brands that is the AVIF
//! plugin. [`Outcome::NotOpened`] says so. A file it opens but cannot decode
//! fails.

use std::ffi::{CStr, c_char, c_int, c_void};
use std::ptr;
use std::sync::OnceLock;

use crate::decode::{DecodeError, large_decode, with_capacity};
use crate::exif::Metadata;
use crate::image::{Image, check_size};

/// libheif's `struct heif_error`, returned by value.
#[repr(C)]
struct HeifError {
    code: c_int,
    subcode: c_int,
    message: *const c_char,
}

/// The fields of `struct heif_decoding_options` up to
/// `convert_hdr_to_8bit`. libheif only adds fields at the end, so this start
/// is the same in every version; the struct itself comes from
/// `heif_decoding_options_alloc`.
#[repr(C)]
struct DecodingOptions {
    version: u8,
    ignore_transformations: u8,
    start_progress: *mut c_void,
    on_progress: *mut c_void,
    end_progress: *mut c_void,
    progress_user_data: *mut c_void,
    convert_hdr_to_8bit: u8,
}

type Ctx = c_void;
type Handle = c_void;
type HeifImage = c_void;

unsafe extern "C" {
    fn heif_init(params: *mut c_void) -> HeifError;
    fn heif_context_alloc() -> *mut Ctx;
    fn heif_context_free(ctx: *mut Ctx);
    fn heif_context_read_from_memory_without_copy(
        ctx: *mut Ctx,
        mem: *const c_void,
        size: usize,
        options: *const c_void,
    ) -> HeifError;
    fn heif_context_set_max_decoding_threads(ctx: *mut Ctx, max_threads: c_int);
    fn heif_context_get_primary_image_handle(ctx: *mut Ctx, handle: *mut *mut Handle) -> HeifError;
    fn heif_image_handle_release(handle: *const Handle);
    fn heif_image_handle_get_width(handle: *const Handle) -> c_int;
    fn heif_image_handle_get_height(handle: *const Handle) -> c_int;
    fn heif_image_handle_has_alpha_channel(handle: *const Handle) -> c_int;
    fn heif_image_handle_is_premultiplied_alpha(handle: *const Handle) -> c_int;
    fn heif_image_handle_get_luma_bits_per_pixel(handle: *const Handle) -> c_int;
    fn heif_image_handle_get_preferred_decoding_colorspace(
        handle: *const Handle,
        colorspace: *mut c_int,
        chroma: *mut c_int,
    ) -> HeifError;
    fn heif_image_handle_get_number_of_metadata_blocks(
        handle: *const Handle,
        type_filter: *const c_char,
    ) -> c_int;
    fn heif_image_handle_get_list_of_metadata_block_IDs(
        handle: *const Handle,
        type_filter: *const c_char,
        ids: *mut u32,
        count: c_int,
    ) -> c_int;
    fn heif_image_handle_get_metadata_type(handle: *const Handle, id: u32) -> *const c_char;
    fn heif_image_handle_get_metadata_size(handle: *const Handle, id: u32) -> usize;
    fn heif_image_handle_get_metadata(
        handle: *const Handle,
        id: u32,
        out: *mut c_void,
    ) -> HeifError;
    fn heif_decoding_options_alloc() -> *mut DecodingOptions;
    fn heif_decoding_options_free(options: *mut DecodingOptions);
    fn heif_decode_image(
        handle: *const Handle,
        image: *mut *mut HeifImage,
        colorspace: c_int,
        chroma: c_int,
        options: *const DecodingOptions,
    ) -> HeifError;
    fn heif_image_get_plane_readonly(
        image: *const HeifImage,
        channel: c_int,
        stride: *mut c_int,
    ) -> *const u8;
    fn heif_image_get_primary_width(image: *const HeifImage) -> c_int;
    fn heif_image_get_width(image: *const HeifImage, channel: c_int) -> c_int;
    fn heif_image_get_height(image: *const HeifImage, channel: c_int) -> c_int;
    fn heif_image_get_bits_per_pixel(image: *const HeifImage, channel: c_int) -> c_int;
    fn heif_image_get_primary_height(image: *const HeifImage) -> c_int;
    fn heif_image_release(image: *const HeifImage);
}

const COLORSPACE_RGB: c_int = 1;
const COLORSPACE_MONOCHROME: c_int = 2;
const CHROMA_MONOCHROME: c_int = 0;
const CHROMA_INTERLEAVED_RGB: c_int = 10;
const CHROMA_INTERLEAVED_RGBA: c_int = 11;
const CHANNEL_Y: c_int = 0;
const CHANNEL_INTERLEAVED: c_int = 10;
const ERROR_OK: c_int = 0;
const ERROR_MEMORY_ALLOCATION: c_int = 6;
/// `heif_suberror_Security_limit_exceeded`.
const SUBERROR_SECURITY_LIMIT: c_int = 1000;

/// What decoding a file pillow-heif's plugin accepts came to.
pub(crate) enum Outcome {
    /// The pixels as `convert("RGB")` gives them, and the orientation the
    /// backend turns them by.
    Decoded(Image, u16),
    /// pillow-heif could not open the file, so Pillow tries its next plugin;
    /// the error is what that plugin's failure would leave.
    NotOpened(DecodeError),
}

/// Decode `data`, a file whose brand pillow-heif accepts.
///
/// # Errors
///
/// The error of a file pillow-heif opens but cannot decode: see
/// [`error`] for how libheif's errors map to [`DecodeError`].
pub(crate) fn decode(data: &[u8]) -> Result<Outcome, DecodeError> {
    let context = Context::new()?;
    // The open: what pillow-heif's `HeifFile` reads, with Pillow's size
    // check after it. A failure here is the plugin's `SyntaxError`.
    let opened = match context.open(data) {
        Ok(opened) => opened,
        Err(error) => return Ok(Outcome::NotOpened(error)),
    };
    let (width, height) = (opened.width, opened.height);
    check_size(width, height)?;
    // The load.
    let image = opened.decode()?;
    Ok(Outcome::Decoded(image, opened.orientation))
}

/// A libheif context, freed when dropped.
struct Context(*mut Ctx);

impl Context {
    fn new() -> Result<Self, DecodeError> {
        // libheif starts itself on the first context, but reads its
        // started flag without a lock: two threads opening their first
        // file at once would race. Start it once, here, instead.
        static STARTED: OnceLock<Result<(), String>> = OnceLock::new();
        STARTED
            .get_or_init(|| {
                // SAFETY: null asks for the default parameters.
                check(unsafe { heif_init(ptr::null_mut()) }).map_err(|e| e.to_string())
            })
            .clone()
            .map_err(DecodeError::Unsupported)?;
        // SAFETY: no arguments; a null result is checked.
        let ctx = unsafe { heif_context_alloc() };
        if ctx.is_null() {
            return Err(DecodeError::OutOfMemory("a libheif context".into()));
        }
        Ok(Self(ctx))
    }

    /// pillow-heif's `_load_file` and `HeifImage.__init__` for the primary
    /// image: the container, the image's handle and mode, and its metadata.
    fn open<'a>(&'a self, data: &'a [u8]) -> Result<Opened<'a>, DecodeError> {
        // SAFETY: `data` outlives the context, which `Opened` borrows, and
        // libheif only reads it.
        check(unsafe {
            heif_context_read_from_memory_without_copy(
                self.0,
                data.as_ptr().cast(),
                data.len(),
                ptr::null(),
            )
        })?;
        // Threads go across pictures, not inside one; the pixels are the
        // same either way.
        // SAFETY: a live context.
        unsafe { heif_context_set_max_decoding_threads(self.0, 0) };
        let mut handle = ptr::null_mut();
        // SAFETY: a live context and a place for the handle.
        check(unsafe { heif_context_get_primary_image_handle(self.0, &mut handle) })?;
        let handle = HandleGuard(handle);
        let (mut colorspace, mut chroma) = (0, 0);
        // SAFETY: a live handle and places for the answers.
        check(unsafe {
            heif_image_handle_get_preferred_decoding_colorspace(
                handle.0,
                &mut colorspace,
                &mut chroma,
            )
        })?;
        // SAFETY: a live handle, for each of these.
        let (width, height, alpha, premultiplied, bits) = unsafe {
            (
                heif_image_handle_get_width(handle.0),
                heif_image_handle_get_height(handle.0),
                heif_image_handle_has_alpha_channel(handle.0) != 0,
                heif_image_handle_is_premultiplied_alpha(handle.0) != 0,
                heif_image_handle_get_luma_bits_per_pixel(handle.0),
            )
        };
        let mode = if colorspace == COLORSPACE_MONOCHROME && chroma == CHROMA_MONOCHROME && !alpha {
            if bits > 8 {
                Mode::Grey16(bits)
            } else {
                Mode::Grey
            }
        } else if alpha {
            Mode::Rgba { premultiplied }
        } else {
            Mode::Rgb
        };
        let meta = metadata(handle.0, data.len())?;
        let width = usize::try_from(width).map_err(|_| corrupt("a negative width"))?;
        let height = usize::try_from(height).map_err(|_| corrupt("a negative height"))?;
        Ok(Opened {
            _context: self,
            handle,
            width,
            height,
            mode,
            orientation: meta.orientation(),
        })
    }
}

impl Drop for Context {
    fn drop(&mut self) {
        // SAFETY: allocated by heif_context_alloc; every handle and image
        // made from it is dropped first, as they borrow it.
        unsafe { heif_context_free(self.0) }
    }
}

struct HandleGuard(*mut Handle);

impl Drop for HandleGuard {
    fn drop(&mut self) {
        // SAFETY: a handle libheif gave, released once.
        unsafe { heif_image_handle_release(self.0) }
    }
}

struct ImageGuard(*mut HeifImage);

impl Drop for ImageGuard {
    fn drop(&mut self) {
        // SAFETY: an image libheif gave, released once.
        unsafe { heif_image_release(self.0) }
    }
}

struct OptionsGuard(*mut DecodingOptions);

impl Drop for OptionsGuard {
    fn drop(&mut self) {
        // SAFETY: allocated by heif_decoding_options_alloc, freed once.
        unsafe { heif_decoding_options_free(self.0) }
    }
}

/// The mode pillow-heif's plugin gives the image.
#[derive(Clone, Copy)]
enum Mode {
    Rgb,
    Rgba {
        premultiplied: bool,
    },
    Grey,
    /// `I;16`: grey of this many bits, shifted to 16.
    Grey16(c_int),
}

/// A primary image pillow-heif has opened.
struct Opened<'a> {
    _context: &'a Context,
    handle: HandleGuard,
    width: usize,
    height: usize,
    mode: Mode,
    orientation: u16,
}

impl Opened<'_> {
    /// pillow-heif's `decode_image`, then Pillow's `convert("RGB")`.
    fn decode(&self) -> Result<Image, DecodeError> {
        let (colorspace, chroma, channel, samples) = match self.mode {
            Mode::Grey | Mode::Grey16(_) => {
                (COLORSPACE_MONOCHROME, CHROMA_MONOCHROME, CHANNEL_Y, 1)
            }
            Mode::Rgb => (
                COLORSPACE_RGB,
                CHROMA_INTERLEAVED_RGB,
                CHANNEL_INTERLEAVED,
                3,
            ),
            Mode::Rgba { .. } => (
                COLORSPACE_RGB,
                CHROMA_INTERLEAVED_RGBA,
                CHANNEL_INTERLEAVED,
                4,
            ),
        };
        let pixels = self.width.saturating_mul(self.height);
        // libheif's planes (YCbCr up to 16 bits a sample, then the
        // interleaved result) and the RGB copy.
        let _large = large_decode(pixels.saturating_mul(6 + 4 + 3));
        // SAFETY: no arguments; a null result is checked.
        let options = OptionsGuard(unsafe { heif_decoding_options_alloc() });
        if options.0.is_null() {
            return Err(DecodeError::OutOfMemory("libheif decoding options".into()));
        }
        // pillow-heif's plugin asks for 8 bits, except for grey, which it
        // keeps at its depth. libheif makes interleaved RGB and RGBA 8-bit
        // whatever this says, so it decides only for grey.
        // SAFETY: the start of a live struct, see `DecodingOptions`.
        unsafe {
            (*options.0).convert_hdr_to_8bit = u8::from(!matches!(self.mode, Mode::Grey16(_)));
        }
        let mut image = ptr::null_mut();
        // SAFETY: a live handle, a place for the image and live options.
        check(unsafe {
            heif_decode_image(self.handle.0, &mut image, colorspace, chroma, options.0)
        })?;
        let image = ImageGuard(image);
        let mut stride: c_int = 0;
        // SAFETY: a live image; a null plane is checked.
        let plane = unsafe { heif_image_get_plane_readonly(image.0, channel, &mut stride) };
        if plane.is_null() {
            return Err(DecodeError::Corrupt("heif_image_get_plane failed".into()));
        }
        // pillow-heif's plugin takes the decoded size, which can differ from
        // the header's.
        // SAFETY: a live image.
        let (width, height) = unsafe {
            (
                heif_image_get_primary_width(image.0),
                heif_image_get_primary_height(image.0),
            )
        };
        let width = usize::try_from(width).map_err(|_| corrupt("a negative width"))?;
        let height = usize::try_from(height).map_err(|_| corrupt("a negative height"))?;
        check_size(width, height)?;
        let bytes = if matches!(self.mode, Mode::Grey16(_)) {
            2
        } else {
            1
        };
        let row = width * samples * bytes;
        // The plane must be the size and depth read here. libheif 1.23.7
        // refuses a decoded image that differs from its file, so this only
        // guards against a later libheif that does not.
        // SAFETY: a live image.
        let plane_size = unsafe {
            (
                heif_image_get_width(image.0, channel),
                heif_image_get_height(image.0, channel),
                heif_image_get_bits_per_pixel(image.0, channel),
            )
        };
        if usize::try_from(plane_size.0) != Ok(width)
            || usize::try_from(plane_size.1) != Ok(height)
            || usize::try_from(plane_size.2) != Ok(samples * bytes * 8)
        {
            return Err(corrupt("a decoded plane of another size or depth"));
        }
        let stride = usize::try_from(stride).map_err(|_| corrupt("a negative stride"))?;
        if stride < row {
            return Err(corrupt("a plane narrower than its picture"));
        }
        let len = (height - 1) * stride + row;
        // SAFETY: libheif gives a plane of `height` rows of `stride` bytes,
        // the last at least `row` long, alive while `image` is.
        let plane = unsafe { std::slice::from_raw_parts(plane, len) };
        let mut rgb = with_capacity(width * height * 3)?;
        for y in 0..height {
            to_rgb(&plane[y * stride..y * stride + row], self.mode, &mut rgb);
        }
        Ok(Image::new(width, height, 3, rgb)?)
    }
}

/// One row of the decoded plane, appended to `rgb` as `convert("RGB")`
/// gives it.
fn to_rgb(row: &[u8], mode: Mode, rgb: &mut Vec<u8>) {
    match mode {
        Mode::Rgb => rgb.extend_from_slice(row),
        Mode::Rgba {
            premultiplied: false,
        } => {
            for p in row.chunks_exact(4) {
                rgb.extend_from_slice(&p[..3]);
            }
        }
        // Pillow's rgba2rgb_ for RGBa.
        Mode::Rgba {
            premultiplied: true,
        } => {
            for p in row.chunks_exact(4) {
                let alpha = u32::from(p[3]);
                if alpha == 0 || alpha == 255 {
                    rgb.extend_from_slice(&p[..3]);
                } else {
                    for &c in &p[..3] {
                        rgb.push((255 * u32::from(c) / alpha).min(255) as u8);
                    }
                }
            }
        }
        Mode::Grey => {
            for &v in row {
                rgb.extend_from_slice(&[v, v, v]);
            }
        }
        // pillow-heif shifts each sample to 16 bits; Pillow's I;16 to RGB
        // clips it at 255.
        Mode::Grey16(bits) => {
            let shift = 16 - bits.clamp(9, 16) as u32;
            for s in row.chunks_exact(2) {
                let v = u32::from(u16::from_ne_bytes([s[0], s[1]])) << shift;
                let v = v.min(255) as u8;
                rgb.extend_from_slice(&[v, v, v]);
            }
        }
    }
}

/// The metadata Pillow keeps for the image: pillow-heif's `_retrieve_exif`
/// and `_retrieve_xmp`, then its `set_orientation`.
fn metadata(handle: *const Handle, file_len: usize) -> Result<Metadata, DecodeError> {
    // SAFETY: a live handle; a null filter means every block.
    let count = unsafe { heif_image_handle_get_number_of_metadata_blocks(handle, ptr::null()) };
    let count = usize::try_from(count).unwrap_or(0);
    let mut ids = vec![0u32; count];
    // SAFETY: room for `count` ids.
    let got = unsafe {
        heif_image_handle_get_list_of_metadata_block_IDs(
            handle,
            ptr::null(),
            ids.as_mut_ptr(),
            count as c_int,
        )
    };
    ids.truncate(usize::try_from(got).unwrap_or(0));
    let mut exif: Option<Vec<u8>> = None;
    let mut xmp: Option<Vec<u8>> = None;
    for id in ids {
        // SAFETY: an id libheif listed; the type is a C string or null.
        let kind = unsafe { heif_image_handle_get_metadata_type(handle, id) };
        let kind = if kind.is_null() {
            &[][..]
        } else {
            // SAFETY: a NUL-terminated string owned by the handle.
            unsafe { CStr::from_ptr(kind) }.to_bytes()
        };
        // SAFETY: an id libheif listed.
        let size = unsafe { heif_image_handle_get_metadata_size(handle, id) };
        // 0 is also what libheif gives when the block failed to load. Ask
        // again with no buffer, which libheif never writes to, for the
        // error: a block over libheif's limits fails the file, as in
        // pillow-heif. An empty block holds nothing.
        if size == 0 {
            // SAFETY: an id libheif listed; a null buffer is allowed.
            let error = unsafe { heif_image_handle_get_metadata(handle, id, ptr::null_mut()) };
            if error.code == ERROR_MEMORY_ALLOCATION {
                return Err(error_from(&error));
            }
            continue;
        }
        // A block can only be larger than its file when its extents repeat
        // one part of it; no writer does that.
        if size > file_len {
            return Err(DecodeError::Unsupported(format!(
                "a HEIF metadata block of {size} bytes in a file of {file_len}"
            )));
        }
        let mut block = with_capacity(size)?;
        // SAFETY: room for `size` bytes.
        let error =
            unsafe { heif_image_handle_get_metadata(handle, id, block.as_mut_ptr().cast()) };
        if error.code == ERROR_MEMORY_ALLOCATION {
            // pillow-heif refuses the file: a security limit was met.
            return Err(error_from(&error));
        }
        if error.code != ERROR_OK {
            continue;
        }
        // SAFETY: libheif wrote `size` bytes.
        unsafe { block.set_len(size) };
        match kind {
            b"Exif" if exif.is_none() => {
                let data = exif_payload(&block);
                if !data.is_empty() {
                    exif = Some(data.to_vec());
                }
            }
            b"mime" if xmp.is_none() => xmp = Some(block),
            _ => {}
        }
    }
    if let Some(block) = exif.as_mut() {
        reset_exif_orientation(block);
    }
    if let Some(block) = xmp.as_mut() {
        reset_xmp_orientation(block);
    }
    Ok(Metadata {
        exif,
        xmp,
        ..Metadata::default()
    })
}

/// The EXIF data in a HEIF `Exif` block, as pillow-heif's `_retrieve_exif`
/// cuts it: past the 4-byte offset and the bytes it skips, keeping an
/// `Exif\0\0` mark before the TIFF header.
fn exif_payload(block: &[u8]) -> &[u8] {
    let head = &block[..block.len().min(4)];
    let mut skip = head.iter().fold(0u64, |n, &b| (n << 8) | u64::from(b)) + 4;
    if (block.len() as u64).saturating_sub(skip) <= 4 {
        skip = 4;
    } else if skip >= 6 && &block[(skip - 6) as usize..skip as usize] == b"Exif\0\0" {
        skip -= 6;
    }
    block.get(skip as usize..).unwrap_or(&[])
}

/// pillow-heif's `_get_orientation(info, reset=True)` for the EXIF block:
/// the first IFD0 orientation entry other than 1 is set to 1. Returns the
/// value it had. Any read past the end stops it, as its `except` does.
fn reset_exif_orientation(exif: &mut [u8]) -> Option<u16> {
    let start = if exif.starts_with(b"Exif\0\0") { 6 } else { 0 };
    let tiff = &exif[start..];
    let big = tiff.get(..2)? != b"II";
    let u16_at = |at: usize| -> Option<u16> {
        let b = tiff.get(at..at.checked_add(2)?)?;
        Some(if big {
            u16::from_be_bytes([b[0], b[1]])
        } else {
            u16::from_le_bytes([b[0], b[1]])
        })
    };
    let b = tiff.get(4..8)?;
    let b = [b[0], b[1], b[2], b[3]];
    let pointer = if big {
        u32::from_be_bytes(b)
    } else {
        u32::from_le_bytes(b)
    } as usize;
    let count = u16_at(pointer)?;
    for n in 0..usize::from(count) {
        let at = pointer + 2 + 12 * n;
        if u16_at(at)? != crate::exif::ORIENTATION_TAG {
            continue;
        }
        // `unpack("H", value[0:2])` of `tif_tag[at + 8 : at + 12]`.
        let value = u16_at(at + 8)?;
        if value != 1 {
            let one = if big {
                1u16.to_be_bytes()
            } else {
                1u16.to_le_bytes()
            };
            exif[start + at + 8..start + at + 10].copy_from_slice(&one);
            return Some(value);
        }
    }
    None
}

/// pillow-heif's `_get_orientation_xmp(reset=True)`: where the XMP before
/// its last NUL has a `tiff:Orientation`, every `tiff:Orientation="D"` and
/// `<tiff:Orientation>D</tiff:Orientation>` is removed from it. Re-encoding
/// latin-1 text as UTF-8, which pillow-heif also does, changes no ASCII, so
/// nothing that reads an orientation sees a difference; it is left out.
fn reset_xmp_orientation(xmp: &mut Vec<u8>) {
    let (head_len, nul) = match xmp.iter().rposition(|&b| b == 0) {
        Some(at) => (at, true),
        None => (xmp.len(), false),
    };
    if head_len == 0 {
        return;
    }
    let head = &xmp[..head_len];
    let Some(found) = first_orientation(head) else {
        return;
    };
    let utf8 = std::str::from_utf8(head).is_ok();
    if utf8 && found == 1 {
        return;
    }
    // Two passes, as pillow-heif's two `re.sub` calls.
    let mut out = remove(head, |rest| match rest {
        [
            b't',
            b'i',
            b'f',
            b'f',
            b':',
            b'O',
            b'r',
            b'i',
            b'e',
            b'n',
            b't',
            b'a',
            b't',
            b'i',
            b'o',
            b'n',
            b'=',
            b'"',
            d,
            b'"',
            ..,
        ] if d.is_ascii_digit() => 20,
        _ => 0,
    });
    out = remove(&out, |rest| {
        if rest.starts_with(b"<tiff:Orientation>")
            && rest.get(18).is_some_and(u8::is_ascii_digit)
            && rest[19..].starts_with(b"</tiff:Orientation>")
        {
            38
        } else {
            0
        }
    });
    if nul {
        out.push(0);
    }
    *xmp = out;
}

/// `text` without each match, left to right, of a pattern `matched` gives
/// the length of (0 for none), as `re.sub` removes them.
fn remove(text: &[u8], matched: impl Fn(&[u8]) -> usize) -> Vec<u8> {
    let mut out = Vec::with_capacity(text.len());
    let mut at = 0;
    while at < text.len() {
        match matched(&text[at..]) {
            0 => {
                out.push(text[at]);
                at += 1;
            }
            n => at += n,
        }
    }
    out
}

/// The digit of the first `tiff:Orientation="D` or `tiff:Orientation>D`.
fn first_orientation(text: &[u8]) -> Option<u8> {
    let needle = b"tiff:Orientation";
    let mut from = 0;
    while let Some(at) = text[from..].windows(needle.len()).position(|w| w == needle) {
        let rest = &text[from + at + needle.len()..];
        let digit = match rest {
            [b'=', b'"', d, ..] | [b'>', d, ..] if d.is_ascii_digit() => Some(d - b'0'),
            _ => None,
        };
        if digit.is_some() {
            return digit;
        }
        from += at + 1;
    }
    None
}

fn corrupt(what: &str) -> DecodeError {
    DecodeError::Corrupt(what.into())
}

fn check(error: HeifError) -> Result<(), DecodeError> {
    if error.code == ERROR_OK {
        Ok(())
    } else {
        Err(error_from(&error))
    }
}

/// A libheif error as a [`DecodeError`]: a security limit is a picture too
/// large, as Pillow's decompression bomb check is; a failed allocation is
/// out of memory; an unsupported feature or codec is unsupported; the rest
/// are a damaged file.
fn error_from(error: &HeifError) -> DecodeError {
    let message = if error.message.is_null() {
        format!("libheif error {}.{}", error.code, error.subcode)
    } else {
        // SAFETY: a NUL-terminated string, alive until the next libheif call
        // on the same object; it is copied here, before any.
        unsafe { CStr::from_ptr(error.message) }
            .to_string_lossy()
            .into_owned()
    };
    match (error.code, error.subcode) {
        (ERROR_MEMORY_ALLOCATION, SUBERROR_SECURITY_LIMIT) => {
            DecodeError::Unsupported(format!("over libheif's limits: {message}"))
        }
        (ERROR_MEMORY_ALLOCATION, _) => DecodeError::OutOfMemory(message),
        // Unsupported_filetype, Unsupported_feature, Decoder_plugin_error,
        // Plugin_loading_error.
        (3 | 4 | 7 | 11, _) => DecodeError::Unsupported(message),
        _ => DecodeError::Corrupt(message),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_exif_payload_is_cut_as_pillow_heif_cuts_it() {
        // An offset of 6 to a TIFF header after "Exif\0\0": the mark stays.
        let block = b"\0\0\0\x06Exif\0\0II*\0\x08\0\0\0\0\0";
        assert_eq!(exif_payload(block), b"Exif\0\0II*\0\x08\0\0\0\0\0");
        // An offset of 0.
        let block = b"\0\0\0\0II*\0\x08\0\0\0\0\0";
        assert_eq!(exif_payload(block), b"II*\0\x08\0\0\0\0\0");
        // An offset past the end skips the first 4 bytes only.
        let block = b"\0\0\x10\0II*\0\x08\0\0\0\0\0";
        assert_eq!(exif_payload(block), b"II*\0\x08\0\0\0\0\0");
        assert_eq!(exif_payload(b"\0\0"), b"");
    }

    #[test]
    fn the_first_orientation_other_than_one_is_set_to_one() {
        // Two orientation entries: 1, then 6. The second is reset.
        let mut exif = b"II*\0\x08\0\0\0\x02\0\x12\x01\x03\0\x01\0\0\0\x01\0\0\0\x12\x01\x03\0\x01\0\0\0\x06\0\0\0".to_vec();
        assert_eq!(reset_exif_orientation(&mut exif), Some(6));
        assert_eq!(&exif[30..32], b"\x01\0");
        assert_eq!(reset_exif_orientation(&mut exif), None);
        // A pointer past the end stops it.
        let mut short = b"MM\0*\0\0\0\x40".to_vec();
        assert_eq!(reset_exif_orientation(&mut short), None);
    }

    #[test]
    fn the_xmp_orientation_is_removed_in_both_forms() {
        let mut xmp =
            b"<x tiff:Orientation=\"6\"/><tiff:Orientation>6</tiff:Orientation>\0tail".to_vec();
        reset_xmp_orientation(&mut xmp);
        assert_eq!(xmp, b"<x />\0");
        // An orientation of 1 in UTF-8 text is left alone, tail and all.
        let mut one = b"<x tiff:Orientation=\"1\"/>\0tail".to_vec();
        reset_xmp_orientation(&mut one);
        assert_eq!(one, b"<x tiff:Orientation=\"1\"/>\0tail");
    }
}
