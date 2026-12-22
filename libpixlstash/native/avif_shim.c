/*
 * The AVIF decode of Pillow 13.0.0's src/_avif.c, for libpixlstash.
 *
 * libavif's decoder struct is large and changes between versions, so Rust
 * does not mirror it: this file makes the calls Pillow makes and passes
 * plain values across. Each step names the Pillow function it copies.
 *
 * Pillow's code is under the MIT-CMU licence; see THIRD_PARTY_NOTICES.md.
 */

#include <avif/avif.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

/* What Pillow's AvifDecoder.get_info returns, less the ICC profile. */
typedef struct pxs_avif_info {
    uint32_t width;
    uint32_t height;
    /* 4 for RGBA, 1 for L, 3 for RGB: Pillow's mode. */
    uint32_t channels;
    /* irot_imir_to_exif_orientation. */
    uint32_t orientation;
    const uint8_t *exif;
    size_t exif_len;
    const uint8_t *xmp;
    size_t xmp_len;
} pxs_avif_info;

static void
message(char *err, size_t err_len, const char *what, avifResult result) {
    if (err && err_len) {
        snprintf(err, err_len, "%s: %s", what, avifResultToString(result));
    }
}

/* Pillow's irot_imir_to_exif_orientation, unchanged. */
static uint32_t
irot_imir_to_exif_orientation(const avifImage *image) {
    uint8_t axis = image->imir.axis;
    int imir = image->transformFlags & AVIF_TRANSFORM_IMIR;
    int irot = image->transformFlags & AVIF_TRANSFORM_IROT;
    if (irot) {
        uint8_t angle = image->irot.angle;
        if (angle == 1) {
            if (imir) {
                return axis ? 7 : 5;
            }
            return 8;
        }
        if (angle == 2) {
            if (imir) {
                return axis ? 4 : 2;
            }
            return 3;
        }
        if (angle == 3) {
            if (imir) {
                return axis ? 5 : 7;
            }
            return 6;
        }
    }
    if (imir) {
        return axis ? 2 : 4;
    }
    return 1;
}

/*
 * AvifDecoder_new and _decoder_get_info: parse the container. `data` must
 * stay alive and unchanged until pxs_avif_close. Returns 0, or an
 * avifResult with a message in `err`. On success `*out` must be closed.
 */
int
pxs_avif_open(
    const uint8_t *data,
    size_t len,
    int threads,
    void **out,
    pxs_avif_info *info,
    char *err,
    size_t err_len
) {
    avifDecoder *decoder = avifDecoderCreate();
    avifResult result;
    *out = NULL;
    if (!decoder) {
        message(err, err_len, "Can't allocate decoder", AVIF_RESULT_OUT_OF_MEMORY);
        return AVIF_RESULT_OUT_OF_MEMORY;
    }
    decoder->maxThreads = threads;
    decoder->strictFlags &= ~AVIF_STRICT_CLAP_VALID;
    decoder->strictFlags &= ~AVIF_STRICT_PIXI_REQUIRED;
    decoder->codecChoice = AVIF_CODEC_CHOICE_AUTO;

    result = avifDecoderSetIOMemory(decoder, data, len);
    if (result != AVIF_RESULT_OK) {
        message(err, err_len, "Setting IO memory failed", result);
        avifDecoderDestroy(decoder);
        return result;
    }
    result = avifDecoderParse(decoder);
    if (result != AVIF_RESULT_OK) {
        message(err, err_len, "Failed to decode image", result);
        avifDecoderDestroy(decoder);
        return result;
    }

    avifImage *image = decoder->image;
    info->width = image->width;
    info->height = image->height;
    if (decoder->alphaPresent) {
        info->channels = 4;
    } else if (image->yuvFormat == AVIF_PIXEL_FORMAT_YUV400) {
        info->channels = 1;
    } else {
        info->channels = 3;
    }
    info->orientation = irot_imir_to_exif_orientation(image);
    info->exif = image->exif.size ? image->exif.data : NULL;
    info->exif_len = image->exif.size;
    info->xmp = image->xmp.size ? image->xmp.data : NULL;
    info->xmp_len = image->xmp.size;
    *out = decoder;
    return 0;
}

/*
 * _decoder_get_frame for frame 0: decode it and convert it to 8-bit RGB,
 * RGBA or grey, with libavif's default conversion settings, into `pixels`,
 * which holds `width * channels` bytes a row with no padding. Returns 0, or
 * an avifResult with a message in `err`. The size and channels must be the
 * ones pxs_avif_open gave, as Pillow's raw decoder reads them.
 */
int
pxs_avif_decode(
    void *handle,
    uint8_t *pixels,
    size_t len,
    const pxs_avif_info *info,
    char *err,
    size_t err_len
) {
    avifDecoder *decoder = handle;
    avifRGBImage rgb;
    avifResult result = avifDecoderNthImage(decoder, 0);
    if (result != AVIF_RESULT_OK) {
        message(err, err_len, "Failed to decode frame 0", result);
        return result;
    }
    avifImage *image = decoder->image;
    avifRGBImageSetDefaults(&rgb, image);
    rgb.depth = 8;
    if (decoder->alphaPresent) {
        rgb.format = AVIF_RGB_FORMAT_RGBA;
    } else if (image->yuvFormat == AVIF_PIXEL_FORMAT_YUV400) {
        rgb.format = AVIF_RGB_FORMAT_GRAY;
    } else {
        rgb.format = AVIF_RGB_FORMAT_RGB;
    }
    uint32_t channels = avifRGBFormatChannelCount(rgb.format);
    if (rgb.width != info->width || rgb.height != info->height ||
        channels != info->channels ||
        (size_t)rgb.width * channels * rgb.height != len) {
        /* Pillow's raw decoder would read a buffer of the wrong size. */
        message(err, err_len, "Frame 0 differs from the header", AVIF_RESULT_INVALID_ARGUMENT);
        return AVIF_RESULT_INVALID_ARGUMENT;
    }
    rgb.rowBytes = rgb.width * channels;
    rgb.pixels = pixels;
    result = avifImageYUVToRGB(image, &rgb);
    if (result != AVIF_RESULT_OK) {
        message(err, err_len, "Conversion from YUV failed", result);
        return result;
    }
    return 0;
}

void
pxs_avif_close(void *handle) {
    if (handle) {
        avifDecoderDestroy((avifDecoder *)handle);
    }
}
