#pragma once

#include <algorithm>
#include <array>
#include <cstdint>
#include <limits>
#include <string>
#include <unordered_map>
#include <vector>

#include <wolverine/event.hpp>
#include <wolverine/event_traits.hpp>

namespace mbo::auction {

using namespace cfi::wolverine;

inline constexpr int64_t second = 1000000000LL;
inline constexpr int64_t minute = 60 * second;
inline constexpr int64_t auction_end = 33900 * second;
inline constexpr int64_t am_open = 34200 * second;
inline constexpr int64_t am_close = 41400 * second;
inline constexpr int64_t pm_open = 46800 * second;
inline constexpr int64_t last_frame = 53820 * second; // 14:57:00
inline constexpr int row_count = 241;
inline constexpr int feature_count = 27;
inline constexpr double nan = std::numeric_limits<double>::quiet_NaN();

inline std::vector<std::string> column_names() {
    std::vector<std::string> names{"date", "secID", "timeTag"};
    for (auto group : {"order", "cancel", "trade"}) {
        for (auto side : {"bid", "ask", "all"}) {
            for (auto measure : {"vol", "amt", "cnt"}) {
                names.push_back(std::string("auction_") + group + "_" + side + "_" + measure);
            }
        }
    }
    return names;
}

inline int time_tag(int row) {
    return row <= 120 ? row * 20 : 2401 + (row - 120) * 20;
}

// The opening frame also supplies 09:31 flows. All subsequent membership
// follows frame time, including the separate 13:00 frame in the 13:01 row.
// Include frames through 14:57:00; the 14:58-15:00 output rows remain NaN.
inline int frame_window(int64_t t) {
    if (t >= am_open && t <= am_close) {
        return std::max(1, static_cast<int>((t - am_open + minute - 1) / minute));
    }
    if (t >= pm_open && t <= last_frame) {
        return 120 + std::max(1, static_cast<int>((t - pm_open + minute - 1) / minute));
    }
    return -1;
}

struct Amounts {
    std::array<double, 3> values{}; // vol, amt, cnt

    void add(double price, int64_t qty, bool count = true) {
        values[0] += qty;
        values[1] += price * qty;
        values[2] += count;
    }
};

using Sides = std::array<Amounts, 2>;

struct Bar {
    Sides cancels;
    Sides trades;
};

struct Order {
    double price;
    int64_t remaining;
    int side;
    int cancel_row = -1;
    int trade_row = -1;
};

struct Instrument {
    // Only the opening-auction cohort is retained; no continuous order is
    // added. Per-order row stamps deduplicate each flow independently.
    std::unordered_map<uint64_t, Order> orders;
    Sides opening;

    void reduce(uint64_t id, int64_t qty) {
        const auto it = orders.find(id);
        if (it == orders.end()) return;
        it->second.remaining -= qty;
        if (it->second.remaining == 0) orders.erase(it);
    }

    void cancel(int row, uint64_t id, int64_t qty, Bar &bar) {
        const auto it = orders.find(id);
        if (it == orders.end()) return;
        auto &order = it->second;
        bar.cancels[order.side].add(order.price, qty, order.cancel_row != row);
        order.cancel_row = row;
        reduce(id, qty);
    }

    void trade(int row, uint64_t bid_id, uint64_t ask_id, Side aggressor,
               double price, int64_t qty, Bar &bar) {
        const int passive_side = aggressor == Side::BID ? 1 : 0;
        const uint64_t passive_id = passive_side == 0 ? bid_id : ask_id;
        const auto it = orders.find(passive_id);
        if (it != orders.end()) {
            auto &order = it->second;
            bar.trades[passive_side].add(price, qty, order.trade_row != row);
            order.trade_row = row;
        }
        // Both legs consume inventory; only the passive leg contributes a flow.
        reduce(bid_id, qty);
        reduce(ask_id, qty);
    }
};

class Features {
public:
    void start(size_t instruments) {
        instruments_ = instruments;
        bars_.assign(row_count * instruments_, {});
        states_.clear();
        states_.resize(instruments_);
    }

    void on_mbo(const CsMboEvent *ev) {
        const int row = frame_window(ev->exchtime);
        if (row < 0) return;
        const bool opening_frame = ev->exchtime == am_open;

        using O = CsMboEvent::OrderFldType;
        using C = CsMboEvent::CancelFldType;
        using T = CsMboEvent::TradeFldType;
        const auto *cc = CsMboUtils::get_fld<C::Cnt>(ev);
        const auto *ct = CsMboUtils::get_fld<C::Exchtime>(ev);
        const auto *ci = CsMboUtils::get_fld<C::OrderId>(ev);
        const auto *cq = CsMboUtils::get_fld<C::Qty>(ev);
        const auto *tc = CsMboUtils::get_fld<T::Cnt>(ev);
        const auto *tt = CsMboUtils::get_fld<T::Exchtime>(ev);
        const auto *tq = CsMboUtils::get_fld<T::Qty>(ev);
        const auto *tp = CsMboUtils::get_fld<T::Price>(ev);
        const auto *ts = CsMboUtils::get_fld<T::Side>(ev);
        const auto *tb = CsMboUtils::get_fld<T::BidId>(ev);
        const auto *ta = CsMboUtils::get_fld<T::AskId>(ev);

        if (opening_frame) {
            const auto *oc = CsMboUtils::get_fld<O::Cnt>(ev);
            const auto *ot = CsMboUtils::get_fld<O::Exchtime>(ev);
            const auto *oi = CsMboUtils::get_fld<O::OrderId>(ev);
            const auto *oq = CsMboUtils::get_fld<O::Qty>(ev);
            const auto *op = CsMboUtils::get_fld<O::Price>(ev);
            const auto *os = CsMboUtils::get_fld<O::Side>(ev);
            for (size_t ins = 0; ins < instruments_; ++ins) {
                auto &state = states_[ins];
                // Register all qualifying orders before deductions: the three
                // streams are separate and their tied timestamps need no sort.
                for (uint32_t j = 0; j < oc[ins]; ++j) {
                    if (ot[ins][j] >= auction_end) continue;
                    state.orders.emplace(oi[ins][j], Order{
                        op[ins][j], oq[ins][j], os[ins][j] == Side::BID ? 0 : 1});
                }
                for (uint32_t j = 0; j < cc[ins]; ++j) {
                    if (ct[ins][j] < am_open) state.reduce(ci[ins][j], cq[ins][j]);
                }
                for (uint32_t j = 0; j < tc[ins]; ++j) {
                    if (tt[ins][j] >= am_open) continue;
                    // Opening-auction executions reduce BOTH orders regardless
                    // of the feed's nominal aggressor flag.
                    state.reduce(tb[ins][j], tq[ins][j]);
                    state.reduce(ta[ins][j], tq[ins][j]);
                }
                for (const auto &[id, order] : state.orders) {
                    state.opening[order.side].add(order.price, order.remaining);
                }
            }
        }

        for (size_t ins = 0; ins < instruments_; ++ins) {
            auto &state = states_[ins];
            auto &bar = bars_[row * instruments_ + ins];
            for (uint32_t j = 0; j < cc[ins]; ++j) {
                if (opening_frame && ct[ins][j] < am_open) continue;
                state.cancel(row, ci[ins][j], cq[ins][j], bar);
            }
            for (uint32_t j = 0; j < tc[ins]; ++j) {
                if (opening_frame && tt[ins][j] < am_open) continue;
                state.trade(row, tb[ins][j], ta[ins][j], ts[ins][j],
                            tp[ins][j], tq[ins][j], bar);
            }
        }
    }

    std::array<double, feature_count> result(int row, size_t ins) const {
        std::array<double, feature_count> values;
        values.fill(nan);
        if (row >= 238) return values;
        if (row == 0) {
            write_sides(values, 0, states_[ins].opening);
        } else {
            const auto &bar = bars_[row * instruments_ + ins];
            write_sides(values, 9, bar.cancels);
            write_sides(values, 18, bar.trades);
        }
        return values;
    }

private:
    static void write_sides(std::array<double, feature_count> &values, int offset,
                            const Sides &sides) {
        for (int measure = 0; measure < 3; ++measure) {
            const double bid = sides[0].values[measure];
            const double ask = sides[1].values[measure];
            values[offset + measure] = bid;
            values[offset + 3 + measure] = ask;
            values[offset + 6 + measure] = bid + ask;
        }
    }

    size_t instruments_ = 0;
    std::vector<Bar> bars_;
    std::vector<Instrument> states_;
};

} // namespace mbo::auction
