#pragma once

#include "dataset.hpp"
#include "strategies.hpp"
#include <cstring>

// SQL blobs may be unaligned. Each occurrence of a probe yields every
// matching row, including runs spanning multiple output chunks.
struct LookupBatch {
    std::vector<int64_t> keys;
    size_t next = 0, pos = 0;

    void assign(const void* blob, size_t bytes) {
        if (!blob || !bytes || bytes % sizeof(int64_t))
            throw std::invalid_argument("expected packed int64 lookup keys");
        keys.resize(bytes / sizeof(int64_t));
        std::memcpy(keys.data(), blob, bytes);
        next = pos = 0;
    }

    bool pop(const Dataset& data, const SearchStrategy& index, size_t& row) {
        while (!next || pos == data.size() || data.keys[pos] != keys[next-1]) {
            if (next == keys.size()) return false;
            pos = index.seek_lower_bound(keys[next++]);
        }
        row = pos++;
        return true;
    }
};
