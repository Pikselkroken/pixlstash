# The AVIF shim, built by build.py against the libavif headers it installed
# first. libavif itself is linked by the crate's build.rs.
cmake_minimum_required(VERSION 3.16)
project(pixlstash_native C)

add_library(pixlstash_native STATIC avif_shim.c)
target_include_directories(pixlstash_native PRIVATE "${CMAKE_INSTALL_PREFIX}/include")
set_target_properties(pixlstash_native PROPERTIES C_STANDARD 99)
install(TARGETS pixlstash_native ARCHIVE DESTINATION lib)
