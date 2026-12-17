# SOSD pins RadixSpline 7f8b5383. Keep the checkout untouched and adapt only
# the headers used by radix_study. Fail if the expected upstream code changes.
set(rs_source "${CMAKE_CURRENT_SOURCE_DIR}/third_party/SOSD/competitors/rs/include/rs")
set(RS_INCLUDE_DIR "${CMAKE_CURRENT_BINARY_DIR}/radix_include")
if(NOT EXISTS "${rs_source}/builder.h")
    message(FATAL_ERROR "Run git -C third_party/SOSD submodule update --init --depth 1 -- competitors/rs")
endif()
configure_file("${rs_source}/common.h" "${RS_INCLUDE_DIR}/rs/common.h" COPYONLY)

function(adapt_rs_header header before after)
    set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${rs_source}/${header}")
    file(READ "${rs_source}/${header}" contents)
    string(FIND "${contents}" "${before}" position)
    if(position EQUAL -1)
        message(FATAL_ERROR "Unexpected RadixSpline ${header}. Check the SOSD submodule revision.")
    endif()
    string(REPLACE "${before}" "${after}" contents "${contents}")
    file(GENERATE OUTPUT "${RS_INCLUDE_DIR}/rs/${header}" CONTENT "${contents}")
endfunction()

# unsigned long is only 32 bits on Windows.
adapt_rs_header(builder.h "__builtin_clzl(diff)" "__builtin_clzll(diff)")
# Compare buffer capacities like Sparse and PGM. GetSize() includes the inline
# object and counts used elements only, so add a separate accessor.
adapt_rs_header(radix_spline.h "  // Returns the size in bytes." [=[  size_t RetainedBytes() const {
    return radix_table_.capacity() * sizeof(uint32_t) + spline_points_.capacity() * sizeof(Coord<KeyType>);
  }

  // Returns the size in bytes.]=])
