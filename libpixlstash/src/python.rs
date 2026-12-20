//! The Python module: numpy arrays in, numpy arrays out.
//!
//! An image is a `uint8` array of shape `(height, width)` for grey,
//! `(height, width, 3)` for RGB or `(height, width, 4)` for RGBA, in any
//! memory layout. Each function
//! releases the GIL while it works, so loader threads run in parallel.

use numpy::{PyArray1, PyArrayDyn, PyArrayMethods, PyReadonlyArrayDyn, PyUntypedArrayMethods};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use crate::image::{Image, ImageError};
use crate::{opencv, orient, pillow, preprocess};

fn value_error(err: ImageError) -> PyErr {
    PyValueError::new_err(err.to_string())
}

/// Copy a numpy array into an [`Image`], and say whether it had a channel
/// axis, so the result can be given back in the same shape.
fn to_image(array: &PyReadonlyArrayDyn<'_, u8>) -> PyResult<(Image, bool)> {
    let shape = array.shape().to_vec();
    let (height, width, channels, has_axis) = match shape.as_slice() {
        [h, w] => (*h, *w, 1, false),
        [h, w, c] => (*h, *w, *c, true),
        _ => {
            return Err(PyValueError::new_err(format!(
                "an image is (height, width) or (height, width, channels); got shape {shape:?}"
            )));
        }
    };
    // A contiguous array is copied in one go; any other view is read in
    // logical order, so a reversed or sliced view works too.
    let data: Vec<u8> = match array.as_slice() {
        Ok(slice) => slice.to_vec(),
        Err(_) => array.as_array().iter().copied().collect(),
    };
    let image = Image::new(width, height, channels, data).map_err(value_error)?;
    Ok((image, has_axis))
}

/// Give an [`Image`] back as a numpy array.
fn to_array<'py>(
    py: Python<'py>,
    image: Image,
    with_axis: bool,
) -> PyResult<Bound<'py, PyArrayDyn<u8>>> {
    let (w, h, c) = (image.width(), image.height(), image.channels());
    let flat = PyArray1::from_vec(py, image.into_data());
    let shape: Vec<usize> = if with_axis || c != 1 {
        vec![h, w, c]
    } else {
        vec![h, w]
    };
    flat.reshape(shape)
}

/// Give a float vector back as a numpy array of the given shape.
fn to_float_array<'py>(
    py: Python<'py>,
    values: Vec<f32>,
    shape: Vec<usize>,
) -> PyResult<Bound<'py, PyArrayDyn<f32>>> {
    PyArray1::from_vec(py, values).reshape(shape)
}

/// Resize as Pillow's ``Image.resize((width, height), filter)`` does for an
/// ``L``, ``RGB`` or ``RGBA`` image (a 4-channel array is RGBA).
///
/// ``filter`` is ``"nearest"``, ``"box"``, ``"bilinear"``, ``"hamming"``,
/// ``"bicubic"`` or ``"lanczos"``.
#[pyfunction]
#[pyo3(signature = (image, width, height, filter = "bicubic"))]
fn resize_pillow<'py>(
    py: Python<'py>,
    image: PyReadonlyArrayDyn<'py, u8>,
    width: usize,
    height: usize,
    filter: &str,
) -> PyResult<Bound<'py, PyArrayDyn<u8>>> {
    let nearest = filter.eq_ignore_ascii_case("nearest");
    let filter = if nearest {
        None
    } else {
        Some(
            pillow::Filter::from_name(filter)
                .ok_or_else(|| PyValueError::new_err(format!("unknown filter {filter:?}")))?,
        )
    };
    let (img, axis) = to_image(&image)?;
    let out = py
        .detach(|| match filter {
            Some(filter) => pillow::resize(&img, width, height, filter),
            None => pillow::resize_nearest(&img, width, height),
        })
        .map_err(value_error)?;
    to_array(py, out, axis)
}

/// Resize as ``cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA)``.
#[pyfunction]
fn resize_area<'py>(
    py: Python<'py>,
    image: PyReadonlyArrayDyn<'py, u8>,
    width: usize,
    height: usize,
) -> PyResult<Bound<'py, PyArrayDyn<u8>>> {
    let (img, axis) = to_image(&image)?;
    let out = py
        .detach(|| opencv::resize_area(&img, width, height))
        .map_err(value_error)?;
    to_array(py, out, axis)
}

/// Turn the image upright for an EXIF orientation of 1 to 8, as
/// ``ImageOps.exif_transpose`` does.
#[pyfunction]
fn exif_transpose<'py>(
    py: Python<'py>,
    image: PyReadonlyArrayDyn<'py, u8>,
    orientation: u16,
) -> PyResult<Bound<'py, PyArrayDyn<u8>>> {
    let (img, axis) = to_image(&image)?;
    let out = py
        .detach(|| orient::exif_transpose(&img, orientation))
        .map_err(value_error)?;
    to_array(py, out, axis)
}

/// CLIP's preprocessing: a ``float32`` array of shape ``(3, 224, 224)``.
///
/// ``image`` is the picture's grey, RGB or RGBA pixels. For a ``P`` or ``1``
/// picture, pass ``picture.convert("RGB")`` and ``nearest=True``: Pillow
/// resizes those with nearest neighbour.
#[pyfunction]
#[pyo3(signature = (image, nearest = false))]
fn clip_preprocess<'py>(
    py: Python<'py>,
    image: PyReadonlyArrayDyn<'py, u8>,
    nearest: bool,
) -> PyResult<Bound<'py, PyArrayDyn<f32>>> {
    let (img, _) = to_image(&image)?;
    let out = py
        .detach(|| preprocess::clip_preprocess(&img, nearest))
        .map_err(value_error)?;
    let side = preprocess::CLIP_IMAGE_SIZE;
    to_float_array(py, out, vec![3, side, side])
}

/// WD14's preprocessing of an RGB image: a ``float32`` BGR array of shape
/// ``(size, size, 3)``.
#[pyfunction]
#[pyo3(signature = (image, size = preprocess::WD14_IMAGE_SIZE))]
fn wd14_preprocess<'py>(
    py: Python<'py>,
    image: PyReadonlyArrayDyn<'py, u8>,
    size: usize,
) -> PyResult<Bound<'py, PyArrayDyn<f32>>> {
    let (img, _) = to_image(&image)?;
    let out = py
        .detach(|| preprocess::wd14_preprocess(&img, size))
        .map_err(value_error)?;
    to_float_array(py, out, vec![size, size, 3])
}

/// The ``libpixlstash`` Python module.
#[pymodule]
fn libpixlstash(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add_function(wrap_pyfunction!(resize_pillow, m)?)?;
    m.add_function(wrap_pyfunction!(resize_area, m)?)?;
    m.add_function(wrap_pyfunction!(exif_transpose, m)?)?;
    m.add_function(wrap_pyfunction!(clip_preprocess, m)?)?;
    m.add_function(wrap_pyfunction!(wd14_preprocess, m)?)?;
    Ok(())
}
