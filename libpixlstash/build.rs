//! Links the static C and C++ libraries `native/build.py` builds, when the
//! `native` feature is on: libheif and libde265 for HEIC and HEIF, libavif,
//! dav1d and libyuv for AVIF, and the AVIF shim.

use std::env;
use std::fs;
use std::path::PathBuf;

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-env-changed=LIBPIXLSTASH_NATIVE");
    if env::var_os("CARGO_FEATURE_NATIVE").is_none() {
        return;
    }
    let crate_dir = PathBuf::from(env::var("CARGO_MANIFEST_DIR").expect("set by cargo"));
    let prefix = env::var_os("LIBPIXLSTASH_NATIVE")
        .map(PathBuf::from)
        .unwrap_or_else(|| crate_dir.join("target").join("native"));
    // A path with a line break would end the cargo directive it is in.
    if prefix.to_string_lossy().contains(['\n', '\r']) {
        panic!("LIBPIXLSTASH_NATIVE holds a line break");
    }
    let link = prefix.join("link.txt");
    let names = fs::read_to_string(&link).unwrap_or_else(|e| {
        panic!(
            "the native feature needs the libraries from native/build.py; \
             {} cannot be read ({e}). Run `python native/build.py`, or set \
             LIBPIXLSTASH_NATIVE to its --prefix.",
            link.display()
        )
    });
    // The shim, and the script that pins the libraries' versions and
    // options, must be the ones in the tree: a prefix left from an older
    // build is refused, not linked.
    println!("cargo:rerun-if-changed={}", link.display());
    for file in ["avif_shim.c", "build.py"] {
        let ours = crate_dir.join("native").join(file);
        println!("cargo:rerun-if-changed={}", ours.display());
        let built = fs::read(prefix.join(file)).unwrap_or_default();
        if fs::read(&ours).expect("the file is in the crate") != built {
            panic!(
                "{} was built from another native/{file}; run `python native/build.py` again",
                prefix.display()
            );
        }
    }
    println!(
        "cargo:rustc-link-search=native={}",
        prefix.join("lib").display()
    );
    for name in names.lines().map(str::trim).filter(|n| !n.is_empty()) {
        if !name.chars().all(|c| c.is_ascii_alphanumeric() || c == '_') {
            panic!("{}: {name:?} is not a library name", link.display());
        }
        println!("cargo:rustc-link-lib=static={name}");
    }
    // libheif, libde265 and libyuv are C++.
    let target = env::var("CARGO_CFG_TARGET_OS").expect("set by cargo");
    let env_ = env::var("CARGO_CFG_TARGET_ENV").unwrap_or_default();
    match (target.as_str(), env_.as_str()) {
        ("macos" | "ios", _) => println!("cargo:rustc-link-lib=dylib=c++"),
        ("windows", "msvc") => {}
        _ => println!("cargo:rustc-link-lib=dylib=stdc++"),
    }
}
