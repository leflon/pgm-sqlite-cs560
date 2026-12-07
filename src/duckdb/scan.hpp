#pragma once

#include "dataset.hpp"
#include "strategies.hpp"
#include "study.hpp"
#include "duckdb.hpp"

// The connection owns the registered function. The immutable dataset and index outlive its scans.
struct ScanSource : duckdb::TableFunctionInfo {
    ScanSource(const Dataset& data, const study::Candidate& candidate);
    const Dataset& data;
    std::unique_ptr<SearchStrategy> index;
    size_t seeks = 0;
};

void register_scan(duckdb::Connection& connection, const duckdb::shared_ptr<ScanSource>& source);
