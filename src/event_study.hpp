#pragma once

#include <cstdint>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

namespace eventstudy {

struct Event {
    int64_t ts, device, error, id;
};

struct Window {
    int64_t lo, hi, device;
};

enum class Path { Native, Time, Device };

struct Result {
    int64_t matched, checksum, prepare_ns, execute_ns;
};

class Engine {
public:
    virtual ~Engine() = default;
    virtual std::string version() const = 0;
    // "time", "device", "scan", "index_unspecified", or "other".
    virtual std::string explain(const Window& window, Path path) = 0;
    virtual Result run(const Window& window, Path path) = 0;
    virtual bool supports_likelihood() const { return false; }
    virtual std::string explain_likelihood(const Window&, double, double) {
        throw std::logic_error("planner likelihood hints unavailable");
    }
    virtual Result run_likelihood(const Window&, double, double) {
        throw std::logic_error("planner likelihood hints unavailable");
    }
};

// Each standalone target supplies its own engine adapter.
std::unique_ptr<Engine> make_engine(const std::vector<Event>& events);

}  // namespace eventstudy
