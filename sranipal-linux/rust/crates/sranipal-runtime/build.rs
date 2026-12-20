fn main() {
    // The SDK and the desktop host consume the same Windows-compatible INI file.
    println!("cargo:rerun-if-changed=../../../native/user_config.h");
    println!("cargo:rerun-if-changed=../../../native/user_config.c");
    cc::Build::new()
        .file("../../../native/user_config.c")
        .compile("sranipal_user_config");
}
