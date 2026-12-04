#pragma once

#include <algorithm>
#include <cmath>
#include <cstdint>
#include <limits>

// Trading-day clock and the 242-row output schedule shared by every feature family.
namespace feature::mbo {

inline constexpr int64_t second = 1000000000LL;
inline constexpr int64_t minute = 60 * second;
inline constexpr int64_t auction_end = 33900 * second;    // 09:25:00
inline constexpr int64_t am_open = 34200 * second;        // 09:30:00
inline constexpr int64_t am_close = 41400 * second;       // 11:30:00
inline constexpr int64_t pm_open = 46800 * second;        // 13:00:00
inline constexpr int64_t continuous_end = 53820 * second; // 14:57:00
inline constexpr int64_t market_close = 54000 * second;   // 15:00:00
inline constexpr int64_t closing_frame = 54060 * second;  // 15:01:00 final frame
inline constexpr double nan = std::numeric_limits<double>::quiet_NaN();

inline constexpr int row_count = 242;
inline constexpr int am_last_row = 120;   // 11:30
inline constexpr int pm_first_row = 121;  // 13:00, the 13:00:00 frame alone
inline constexpr int pm_last_row = 238;   // 14:57
inline constexpr int closing_row = 241;   // labelled 15:00, holds the whole 15:01 frame

// Output row of a frame time. The 09:30 frame maps to row 0; its messages at or
// after 09:30 are split into row 1 by the engine. Rows 239/240 have no frames.
inline int frame_row(int64_t t) {
    if (t == am_open) return 0;
    if (t > am_open && t <= am_close) return static_cast<int>((t - am_open + minute - 1) / minute);
    if (t == pm_open) return pm_first_row;
    if (t > pm_open && t <= continuous_end) {
        return pm_first_row + static_cast<int>((t - pm_open + minute - 1) / minute);
    }
    if (t == closing_frame) return closing_row;
    return -1;
}

// Row that this frame completes, or -1 when the row continues into later frames.
inline int completed_row(int64_t t) {
    const int row = frame_row(t);
    if (row < 0) return -1;
    return t % minute == 0 || t == closing_frame ? row : -1;
}

// 09:30 -> 0, 11:30 -> 2400, 13:00 -> 2401, 14:57 -> 4741, 15:00 -> 4801.
inline int time_tag(int row) {
    return row <= am_last_row ? row * 20 : 2401 + (row - pm_first_row) * 20;
}

// Nanoseconds since 09:30 of trading time: the lunch break is removed.
inline int64_t trading_clock(int64_t t) {
    return t - std::clamp(t - am_close, int64_t(0), pm_open - am_close);
}

// Trading-clock difference in seconds.
inline double elapsed(int64_t from, int64_t to) {
    return double(trading_clock(to) - trading_clock(from)) / second;
}

// Message time inside the continuous sessions (09:30-11:30, 13:00-14:57).
inline bool continuous(int64_t t) {
    return (t >= am_open && t <= am_close) || (t >= pm_open && t <= continuous_end);
}

inline bool same_half(int64_t a, int64_t b) { return (a <= am_close) == (b <= am_close); }

inline int64_t cents(double price) { return std::llround(price * 100); }

inline bool valid_price(double price) { return std::isfinite(price) && price > 0; }

} // namespace feature::mbo
