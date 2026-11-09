#pragma once

#include <cmath>
#include <cstdint>
#include <limits>
#include <vector>

#include <wolverine/event.hpp>
#include <wolverine/traits/cs_snapshot_traits.hpp>

namespace snapshot::mid {

using namespace cfi::wolverine;

inline constexpr double nan = std::numeric_limits<double>::quiet_NaN();
inline constexpr int64_t second = 1000000000LL;
inline constexpr int64_t minute = 60 * second;
inline constexpr int64_t am_open = 34200 * second;
inline constexpr int64_t am_close = 41400 * second;
inline constexpr int64_t pm_open = 46800 * second;
inline constexpr int64_t market_close = 54000 * second;
inline constexpr int row_count = 242;

inline int time_tag(int row) {
    if (row == 241) return 4821;
    return row <= 120 ? row * 20 : 2401 + (row - 121) * 20;
}

// Map only exact minute labels. There is no 15:00 output row;
// 14:58/14:59 remain NaN, and the 15:01 frame maps to the last row.
inline int snapshot_row(int64_t t) {
    if (t % minute != 0) return -1;
    if (t == market_close + minute) return 241;
    if (t >= am_open && t <= am_close) {
        return static_cast<int>((t - am_open) / minute);
    }
    if (t >= pm_open && t < market_close) {
        return 121 + static_cast<int>((t - pm_open) / minute);
    }
    return -1;
}

class Features {
public:
    void start(size_t instruments) {
        instruments_ = instruments;
        values_.assign(row_count * instruments_, nan);
    }

    void on_snapshot(const CsSnapshotEvent *ev) {
        const int row = snapshot_row(ev->exchtime);
        // Keep the 14:58/14:59 output rows at their initial NaN values.
        if (row < 0 || row == 239 || row == 240) return;

        using F = CsSnapshotEvent::FldType;
        const auto *bp = CsSnapshotUtils::get_fld<F::bp>(ev);
        const auto *ap = CsSnapshotUtils::get_fld<F::ap>(ev);
        for (size_t ins = 0; ins < instruments_; ++ins) {
            const double bid = bp[0][ins];
            const double ask = ap[0][ins];
            const bool valid_bid = std::isfinite(bid) && bid > 0;
            const bool valid_ask = std::isfinite(ask) && ask > 0;
            double value = nan;
            if (valid_bid && valid_ask) {
                value = (bid + ask) * 0.5;
            } else if (valid_bid) {
                value = bid;
            } else if (valid_ask) {
                value = ask;
            }
            values_[row * instruments_ + ins] = value;
        }
    }

    double result(int row, size_t ins) const {
        return values_[row * instruments_ + ins];
    }

private:
    size_t instruments_ = 0;
    std::vector<double> values_;
};

} // namespace snapshot::mid
