//! libpixlstash: the image and ML preprocessing PixlStash needs, in Rust.
//!
//! The first part of a Rust core for PixlStash (see `docs/libpixlstash-plan.md`
//! in the repository). It reproduces, byte for byte, the image steps the
//! models start with:
//!
//! - [`decode::decode`]: JPEG, PNG, WebP, GIF, BMP, TIFF and, with the
//!   `native` feature, HEIC, HEIF and AVIF to the RGB pixels Pillow gives.
//! - [`pillow::resize`]: Pillow's `Image.resize` for 8-bit images.
//! - [`opencv::resize_area`]: OpenCV's `cv2.resize` with `INTER_AREA`.
//! - [`orient::exif_transpose`]: Pillow's `ImageOps.exif_transpose`.
//! - [`preprocess`]: CLIP's and WD14's preprocessing.
//! - With the `onnx` feature, [`runtime`] runs ONNX models, and [`chain`]
//!   takes a picture's file to a model's answer, as a backend task does.
//!
//! "Byte for byte" is the point. Vectors, tags and scores already stored in
//! people's libraries came from Pillow and OpenCV. A resize that differs by
//! one level in one pixel changes them.
//!
//! With the `python` feature the crate builds a Python module of the same
//! name (see [`python`]), so the Python backend can use it, and the tests can
//! compare it with Pillow and OpenCV directly.

#[cfg(feature = "native")]
mod avif;
mod batch;
pub mod bmp;
#[cfg(feature = "onnx")]
pub mod chain;
pub mod decode;
mod exif;
pub mod gif;
#[cfg(feature = "native")]
mod heif;
pub mod image;
pub mod opencv;
pub mod orient;
pub mod pillow;
pub mod prepare;
pub mod preprocess;
#[cfg(feature = "python")]
pub mod python;
#[cfg(feature = "onnx")]
pub mod runtime;
mod simd;
pub mod tiff;

pub use image::{Image, ImageError};
