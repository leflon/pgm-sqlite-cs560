#pragma once

#include "sqlite3.h"
#include "dataset.hpp"
#include "strategies.hpp"

#include <cstddef>
#include <cstdint>
#include <string>

struct VtabStats {
    std::string table_name;
    std::string strategy_name;
    size_t num_rows = 0;
    size_t raw_data_bytes = 0;
    size_t index_bytes = 0;
    size_t segment_count_l0 = 0;
    size_t total_segments = 0;
    size_t segment_sizeof = 0;
    size_t tree_height = 0;
    uint64_t build_time_ns = 0;
#ifdef PGM_PROFILE_SEEKS
    std::shared_ptr<const SeekProfile> seek_profile;
#endif
};

// Registers the "pgm_vtab" virtual table module and helper inspection SQL functions on `db`.
int register_pgm_vtab(sqlite3* db);

// Retrieves the most recently constructed/connected virtual table's stats by table name.
bool get_vtab_stats(const std::string& table_name, VtabStats* out);
