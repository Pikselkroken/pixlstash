//! An 8-bit image held as interleaved rows, the layout numpy, Pillow and
//! OpenCV all hand over.

use std::fmt;

/// Why an image or an operation on it was refused.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ImageError {
    /// The pixel buffer does not hold `width * height * channels` bytes.
    BufferSize {
        /// Bytes the dimensions need.
        expected: usize,
        /// Bytes given.
        actual: usize,
    },
    /// A channel count the operation does not handle.
    Channels(usize),
    /// A width or height of zero, a side above [`MAX_SIDE`], or more than
    /// [`MAX_PIXELS`] pixels.
    Size {
        /// The width asked for.
        width: usize,
        /// The height asked for.
        height: usize,
    },
    /// An EXIF orientation outside 1 to 8.
    Orientation(u16),
}

impl fmt::Display for ImageError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            ImageError::BufferSize { expected, actual } => {
                write!(
                    f,
                    "the pixel buffer holds {actual} bytes, the size needs {expected}"
                )
            }
            ImageError::Channels(channels) => {
                write!(
                    f,
                    "{channels} channels are not handled here; use 1 (grey), 3 (colour) or 4 (colour with alpha)"
                )
            }
            ImageError::Size { width, height } => {
                write!(f, "a {width} x {height} image cannot be made")
            }
            ImageError::Orientation(value) => {
                write!(f, "EXIF orientation {value} is not one of 1 to 8")
            }
        }
    }
}

impl std::error::Error for ImageError {}

/// The largest side accepted. Larger sides would overflow the `i32` indices
/// Pillow's and OpenCV's arithmetic is carried out in, and no picture is that
/// large.
pub const MAX_SIDE: usize = 1 << 20;

/// The most pixels an image may have: Pillow's own limit, twice
/// `Image.MAX_IMAGE_PIXELS`, above which it refuses to open a picture.
///
/// Without it a caller could ask for a size whose buffer cannot be allocated,
/// and Rust aborts the whole process on a failed allocation instead of
/// returning an error.
pub const MAX_PIXELS: usize = 2 * 89_478_485;

/// An 8-bit image: `height` rows of `width` pixels of `channels` bytes each:
/// 1 for grey, 3 for RGB and 4 for RGBA.
#[derive(Clone, PartialEq, Eq)]
pub struct Image {
    width: usize,
    height: usize,
    channels: usize,
    data: Vec<u8>,
}

impl fmt::Debug for Image {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "Image({} x {} x {})",
            self.width, self.height, self.channels
        )
    }
}

impl Image {
    /// Wrap `data`, checking it holds exactly one byte per sample.
    ///
    /// # Errors
    ///
    /// [`ImageError::Size`] for a zero or oversized side,
    /// [`ImageError::Channels`] for anything but 1, 3 or 4 channels, and
    /// [`ImageError::BufferSize`] when `data` has the wrong length.
    pub fn new(
        width: usize,
        height: usize,
        channels: usize,
        data: Vec<u8>,
    ) -> Result<Self, ImageError> {
        check_size(width, height)?;
        if !matches!(channels, 1 | 3 | 4) {
            return Err(ImageError::Channels(channels));
        }
        let expected = width * height * channels;
        if data.len() != expected {
            return Err(ImageError::BufferSize {
                expected,
                actual: data.len(),
            });
        }
        Ok(Self {
            width,
            height,
            channels,
            data,
        })
    }

    /// An image of the given size with every sample set to `value`.
    ///
    /// # Errors
    ///
    /// As [`Image::new`].
    pub fn filled(
        width: usize,
        height: usize,
        channels: usize,
        value: u8,
    ) -> Result<Self, ImageError> {
        check_size(width, height)?;
        Self::new(
            width,
            height,
            channels,
            vec![value; width * height * channels],
        )
    }

    /// Pixels per row.
    pub fn width(&self) -> usize {
        self.width
    }

    /// Rows.
    pub fn height(&self) -> usize {
        self.height
    }

    /// Bytes per pixel: 1 for grey, 3 for RGB, 4 for RGBA.
    pub fn channels(&self) -> usize {
        self.channels
    }

    /// The samples, row after row.
    pub fn data(&self) -> &[u8] {
        &self.data
    }

    /// Take the samples out.
    pub fn into_data(self) -> Vec<u8> {
        self.data
    }

    /// The samples of row `y`.
    pub fn row(&self, y: usize) -> &[u8] {
        let stride = self.width * self.channels;
        &self.data[y * stride..(y + 1) * stride]
    }

    /// The `width` x `height` region whose top-left pixel is (`left`, `top`).
    ///
    /// # Panics
    ///
    /// When the region does not lie inside the image.
    pub fn crop(&self, left: usize, top: usize, width: usize, height: usize) -> Image {
        assert!(
            left + width <= self.width && top + height <= self.height,
            "crop outside the image"
        );
        let mut data = Vec::with_capacity(width * height * self.channels);
        for y in top..top + height {
            let row = self.row(y);
            data.extend_from_slice(&row[left * self.channels..(left + width) * self.channels]);
        }
        Image {
            width,
            height,
            channels: self.channels,
            data,
        }
    }

    /// An RGB copy, as Pillow's `convert("RGB")` makes it: a grey sample is
    /// repeated in all three channels, and alpha is dropped. An RGB image is
    /// cloned.
    pub fn to_rgb(&self) -> Image {
        let data = match self.channels {
            3 => return self.clone(),
            1 => self.data.iter().flat_map(|&v| [v, v, v]).collect(),
            _ => self
                .data
                .chunks_exact(4)
                .flat_map(|p| [p[0], p[1], p[2]])
                .collect(),
        };
        Image {
            width: self.width,
            height: self.height,
            channels: 3,
            data,
        }
    }

    /// The image with the order of each pixel's channels reversed, as numpy's
    /// `image[:, :, ::-1]`: RGB to BGR and back. A grey image is cloned.
    pub fn reversed_channels(&self) -> Image {
        if self.channels == 1 {
            return self.clone();
        }
        let mut data = vec![0u8; self.data.len()];
        for (dst, src) in data
            .chunks_exact_mut(self.channels)
            .zip(self.data.chunks_exact(self.channels))
        {
            for (d, &s) in dst.iter_mut().zip(src.iter().rev()) {
                *d = s;
            }
        }
        Image {
            width: self.width,
            height: self.height,
            channels: self.channels,
            data,
        }
    }

    /// A borrowed view of the image, which every resize takes.
    pub fn view(&self) -> ImageView<'_> {
        ImageView {
            width: self.width,
            height: self.height,
            channels: self.channels,
            data: &self.data,
        }
    }

    /// Take the samples by mutable reference, for in-place conversions.
    pub(crate) fn data_mut(&mut self) -> &mut [u8] {
        &mut self.data
    }

    pub(crate) fn from_parts(width: usize, height: usize, channels: usize, data: Vec<u8>) -> Image {
        debug_assert_eq!(data.len(), width * height * channels);
        Image {
            width,
            height,
            channels,
            data,
        }
    }
}

/// An image whose samples are borrowed: from an [`Image`], or straight from
/// memory someone else owns, such as a numpy array's.
///
/// Every resize reads its source through a view, so a picture handed over by
/// Python need not be copied first. Anything that takes `impl Into<ImageView>`
/// takes an `&Image` too.
#[derive(Clone, Copy, PartialEq, Eq)]
pub struct ImageView<'a> {
    width: usize,
    height: usize,
    channels: usize,
    data: &'a [u8],
}

impl fmt::Debug for ImageView<'_> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "ImageView({} x {} x {})",
            self.width, self.height, self.channels
        )
    }
}

impl<'a> ImageView<'a> {
    /// View `data`, with the same checks as [`Image::new`].
    ///
    /// # Errors
    ///
    /// As [`Image::new`].
    pub fn new(
        width: usize,
        height: usize,
        channels: usize,
        data: &'a [u8],
    ) -> Result<Self, ImageError> {
        check_size(width, height)?;
        if !matches!(channels, 1 | 3 | 4) {
            return Err(ImageError::Channels(channels));
        }
        let expected = width * height * channels;
        if data.len() != expected {
            return Err(ImageError::BufferSize {
                expected,
                actual: data.len(),
            });
        }
        Ok(Self {
            width,
            height,
            channels,
            data,
        })
    }

    /// Pixels per row.
    pub fn width(&self) -> usize {
        self.width
    }

    /// Rows.
    pub fn height(&self) -> usize {
        self.height
    }

    /// Bytes per pixel: 1 for grey, 3 for RGB, 4 for RGBA.
    pub fn channels(&self) -> usize {
        self.channels
    }

    /// The samples, row after row.
    pub fn data(&self) -> &'a [u8] {
        self.data
    }

    /// The samples of row `y`.
    pub fn row(&self, y: usize) -> &'a [u8] {
        let stride = self.width * self.channels;
        &self.data[y * stride..(y + 1) * stride]
    }

    /// An owned copy.
    pub fn to_image(&self) -> Image {
        Image::from_parts(self.width, self.height, self.channels, self.data.to_vec())
    }
}

impl<'a> From<&'a Image> for ImageView<'a> {
    fn from(image: &'a Image) -> Self {
        image.view()
    }
}

impl Rows for ImageView<'_> {
    fn width(&self) -> usize {
        self.width
    }

    fn height(&self) -> usize {
        self.height
    }

    fn channels(&self) -> usize {
        self.channels
    }

    fn row<'b>(&'b self, y: usize, _scratch: &'b mut Vec<u8>) -> &'b [u8] {
        ImageView::row(self, y)
    }
}

/// Rows of an image, read one at a time.
///
/// A resize that reads its source through this can read an image that is
/// never built whole, such as WD14's padded square: each row is made when it
/// is asked for.
pub(crate) trait Rows {
    /// Pixels per row.
    fn width(&self) -> usize;
    /// Number of rows.
    fn height(&self) -> usize;
    /// Samples per pixel.
    fn channels(&self) -> usize;
    /// Row `y`, `width * channels` samples. A source that has to make the row
    /// writes it into `scratch` and returns that; others ignore `scratch`.
    fn row<'a>(&'a self, y: usize, scratch: &'a mut Vec<u8>) -> &'a [u8];
}

impl Rows for Image {
    fn width(&self) -> usize {
        self.width
    }

    fn height(&self) -> usize {
        self.height
    }

    fn channels(&self) -> usize {
        self.channels
    }

    fn row<'a>(&'a self, y: usize, _scratch: &'a mut Vec<u8>) -> &'a [u8] {
        Image::row(self, y)
    }
}

/// Refuse a zero or oversized side, or more than [`MAX_PIXELS`] pixels.
pub(crate) fn check_size(width: usize, height: usize) -> Result<(), ImageError> {
    check_side(width, height)?;
    if width * height > MAX_PIXELS {
        return Err(ImageError::Size { width, height });
    }
    Ok(())
}

/// Refuse a zero side or one above [`MAX_SIDE`], whatever the pixel count.
pub(crate) fn check_side(width: usize, height: usize) -> Result<(), ImageError> {
    if width == 0 || height == 0 || width > MAX_SIDE || height > MAX_SIDE {
        return Err(ImageError::Size { width, height });
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_size_over_the_pixel_limit_is_refused_before_any_allocation() {
        // Each side is allowed; together they are 2^40 pixels.
        assert_eq!(
            Image::filled(MAX_SIDE, MAX_SIDE, 3, 0),
            Err(ImageError::Size {
                width: MAX_SIDE,
                height: MAX_SIDE
            })
        );
        // The most rows a full-width image may have, and one more.
        let rows = MAX_PIXELS / MAX_SIDE;
        assert!(check_size(MAX_SIDE, rows).is_ok());
        assert!(check_size(MAX_SIDE, rows + 1).is_err());
    }
}
