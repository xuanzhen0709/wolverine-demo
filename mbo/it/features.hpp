#pragma once

#include <algorithm>
#include <array>
#include <cstdint>
#include <limits>
#include <string>
#include <string_view>
#include <tuple>
#include <unordered_map>
#include <vector>

#include <wolverine/event.hpp>
#include <wolverine/event_traits.hpp>

namespace mbo::it {

using namespace cfi::wolverine;

inline constexpr int64_t second = 1000000000LL;
inline constexpr int64_t minute = 60 * second;
inline constexpr int64_t minimum_gap = 10000000LL;
inline constexpr int64_t am_open = 34200 * second;
inline constexpr int64_t am_close = 41400 * second;
inline constexpr int64_t pm_open = 46800 * second;
inline constexpr int64_t continuous_end = 53820 * second;
inline constexpr int row_count = 241;
inline constexpr int measure_count = 8;
inline constexpr int feature_count = 3 * measure_count;
inline constexpr double nan = std::numeric_limits<double>::quiet_NaN();

enum Measure {
    VolSqSum, GapSum, GapSqSum, InvGapSum, InvGapSqSum,
    VolDivGapSum, VolMulGapSum, VolGapRatioSqSum
};

inline constexpr std::array<std::string_view, measure_count> measure_names = {
    "vol_sq_sum", "gap_sum", "gap_sq_sum", "inv_gap_sum", "inv_gap_sq_sum",
    "vol_div_gap_sum", "vol_mul_gap_sum", "vol_gap_ratio_sq_sum"
};

inline std::vector<std::string> column_names() {
    std::vector<std::string> names{"date", "secID", "timeTag"};
    for (auto side : {"bid", "ask", "all"}) {
        for (auto measure : measure_names) {
            names.push_back(std::string("aggr_") + side + "_" + std::string(measure));
        }
    }
    return names;
}

inline int time_tag(int row) {
    return row <= 120 ? row * 20 : 2401 + (row - 120) * 20;
}

// Membership follows mbo/trade's FRAME windows, not individual trade times.
// The opening frame contributes its continuous executions to 09:31; the
// separate 13:00 frame belongs to 13:01. Closing-auction frames are excluded.
inline int frame_window(int64_t t) {
    if (t >= am_open && t <= am_close) {
        return std::max(1, static_cast<int>((t - am_open + minute - 1) / minute));
    }
    if (t >= pm_open && t <= continuous_end) {
        return 120 + std::max(1, static_cast<int>((t - pm_open + minute - 1) / minute));
    }
    return -1;
}

struct Moments {
    std::array<double, measure_count> values{};

    void add(int64_t volume, int64_t elapsed) {
        const double q = static_cast<double>(volume);
        const double d = static_cast<double>(std::max(elapsed, minimum_gap)) / second;
        const double inverse = 1.0 / d;
        const double ratio = q / d;
        values[VolSqSum] += q * q;
        values[GapSum] += d;
        values[GapSqSum] += d * d;
        values[InvGapSum] += inverse;
        values[InvGapSqSum] += inverse * inverse;
        values[VolDivGapSum] += ratio;
        values[VolMulGapSum] += q * d;
        values[VolGapRatioSqSum] += ratio * ratio;
    }
};

struct Bar {
    std::array<Moments, 2> sides;
};

struct Aggressor {
    uint64_t id;
    int64_t first_time;
    int64_t volume;
    int side;
};

struct Instrument {
    // Identity is scoped to a stock/day, direction and CURRENT minute. A fill
    // of an existing order in a later minute contributes only to that minute.
    std::array<std::unordered_map<uint64_t, Aggressor>, 2> pending;
    std::vector<const Aggressor *> ordered;
    int64_t previous_time = am_open;

    void add(int side, uint64_t id, int64_t time, int64_t volume) {
        const auto [position, inserted] = pending[side].try_emplace(
            id, Aggressor{id, time, volume, side});
        if (!inserted) {
            auto &order = position->second;
            order.first_time = std::min(order.first_time, time);
            order.volume += volume;
        }
    }

    void finish(Bar &bar) {
        ordered.clear();
        for (const auto &side : pending) {
            for (const auto &[id, order] : side) ordered.push_back(&order);
        }
        // Within a stock/day, this feed's original order IDs preserve original
        // submission order (codex/mbo_review/mbo-tick-data.md). Restore that
        // order rather than sorting by execution arrival or by volume.
        std::sort(ordered.begin(), ordered.end(), [](const auto *a, const auto *b) {
            return std::tie(a->id, a->side) < std::tie(b->id, b->side);
        });
        for (const auto *order : ordered) {
            // One shared predecessor for BOTH directions. Clipping changes the
            // interval only; the next predecessor remains the actual timestamp.
            bar.sides[order->side].add(order->volume, order->first_time - previous_time);
            previous_time = order->first_time;
        }
        ordered.clear();
        for (auto &side : pending) side.clear();
    }
};

class Features {
public:
    void start(size_t instruments) {
        instruments_ = instruments;
        bars_.assign(row_count * instruments_, {});
        states_.clear();
        states_.resize(instruments_);
        current_row_ = -1;
        afternoon_ = false;
    }

    void on_mbo(const CsMboEvent *ev) {
        const int row = frame_window(ev->exchtime);
        if (row < 0) return;
        if (row != current_row_) {
            finish();
            if (row > 120 && !afternoon_) {
                for (auto &state : states_) state.previous_time = pm_open;
                afternoon_ = true;
            }
            current_row_ = row;
        }

        using T = CsMboEvent::TradeFldType;
        const auto *count = CsMboUtils::get_fld<T::Cnt>(ev);
        const auto *time = CsMboUtils::get_fld<T::Exchtime>(ev);
        const auto *volume = CsMboUtils::get_fld<T::Qty>(ev);
        const auto *side = CsMboUtils::get_fld<T::Side>(ev);
        const auto *bid_id = CsMboUtils::get_fld<T::BidId>(ev);
        const auto *ask_id = CsMboUtils::get_fld<T::AskId>(ev);
        for (size_t ins = 0; ins < instruments_; ++ins) {
            for (uint32_t j = 0; j < count[ins]; ++j) {
                if (ev->exchtime == am_open && time[ins][j] < am_open) continue;
                const int direction = side[ins][j] == Side::BID ? 0 : 1;
                const uint64_t id = direction == 0 ? bid_id[ins][j] : ask_id[ins][j];
                states_[ins].add(direction, id, time[ins][j], volume[ins][j]);
            }
        }
    }

    // A minute is finalized after its last frame has been collected, when the
    // next minute arrives. EOD flushes the last minute before writing output.
    void finish() {
        if (current_row_ < 0) return;
        for (size_t ins = 0; ins < instruments_; ++ins) {
            states_[ins].finish(bars_[current_row_ * instruments_ + ins]);
        }
        current_row_ = -1;
    }

    std::array<double, feature_count> result(int row, size_t ins) const {
        std::array<double, feature_count> values{};
        // 09:30 is opening auction; 14:58/14:59 have no MBO frames; 15:00 is
        // the closing-auction row (timeTag 4801, represented by the 15:01 frame).
        if (row == 0 || row >= 238) {
            values.fill(nan);
            return values;
        }
        const auto &bar = bars_[row * instruments_ + ins];
        for (int measure = 0; measure < measure_count; ++measure) {
            const double bid = bar.sides[0].values[measure];
            const double ask = bar.sides[1].values[measure];
            values[measure] = bid;
            values[measure_count + measure] = ask;
            values[2 * measure_count + measure] = bid + ask;
        }
        return values;
    }

private:
    size_t instruments_ = 0;
    int current_row_ = -1;
    bool afternoon_ = false;
    std::vector<Bar> bars_;
    std::vector<Instrument> states_;
};

} // namespace mbo::it
