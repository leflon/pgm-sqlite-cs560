#pragma once

#include "study.hpp"

#include <memory>

namespace reuse {

class Session {
public:
    virtual ~Session() = default;
    virtual uint64_t read(const std::vector<Query>& queries) = 0;
    // One prepared SQL execution. Keys are packed native int64s in this process.
    virtual uint64_t read_batch(const int64_t* keys, size_t count) = 0;
    virtual size_t index_bytes() const = 0;
    // Called only between completed SQL executions on an immutable snapshot.
    virtual void replace_index(const study::Candidate& candidate) = 0;
};

// Each target supplies its own SQL adapter and keeps the prepared query and
// selected index alive for the lifetime of the returned session.
std::unique_ptr<Session> open_session(const Dataset& dataset, const study::Candidate& candidate, bool batch = false);
std::string engine_version();
// The server resolves relative dataset names in the calling client's directory.
void run_cli(int argc, char** argv, const std::filesystem::path& client_directory = {});

}  // namespace reuse
