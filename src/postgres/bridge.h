#pragma once

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

/* Each guarded SPI operation returns an error string instead of jumping over a C++ frame. */
#define PGM_ERROR_LEN 1024
void* pgm_spi_open(int batch, char* error);
int pgm_spi_read(void* plan, const void* rows, size_t count, size_t stride, int batch,
                 uint64_t* checksum, char* error);
void pgm_spi_close(void);
const char* pgm_server_version(void);

/* The returned values are owned by the active, immutable snapshot. */
int pgm_lookup_values(int64_t key, const int64_t** values, size_t* count);
int pgm_run_driver(int argc, char** argv, const char* directory, char* error);

#ifdef __cplusplus
}
#endif
