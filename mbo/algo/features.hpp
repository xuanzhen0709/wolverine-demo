#pragma once

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <limits>
#include <string>
#include <string_view>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include <wolverine/event.hpp>
#include <wolverine/event_traits.hpp>

namespace mbo::algo {

using namespace cfi::wolverine;

inline constexpr int64_t second = 1000000000LL;
inline constexpr int64_t minute = 60 * second;
inline constexpr int64_t tolerance = 50000000LL;
inline constexpr int64_t am_open = 34200 * second;
inline constexpr int64_t am_close = 41400 * second;
inline constexpr int64_t pm_open = 46800 * second;
inline constexpr int64_t auction_open = 53820 * second;
inline constexpr int64_t market_close = 54000 * second;
inline constexpr int64_t closing_frame = 54060 * second;
inline constexpr int row_count = 241;
inline constexpr int cancel_groups = 4;
inline constexpr int trade_groups = 5;
inline constexpr int feature_count = (cancel_groups + trade_groups) * 6;
inline constexpr double nan = std::numeric_limits<double>::quiet_NaN();

enum Group {
    Cancel1s, Cancel5s, Cancel3xs1min, Cancel3xsAll,
    Trade1s, Trade3s, Trade15s, Trade30sFirst, Trade60sFirst
};

inline constexpr std::array<std::string_view, 9> group_names = {
    "algo_cancel_1s", "algo_cancel_5s", "algo_cancel_3xs_1min", "algo_cancel_3xs_all",
    "algo_trade_1s", "algo_trade_3s", "algo_trade_15s",
    "algo_trade_30s_first", "algo_trade_60s_first"
};

inline std::vector<std::string> column_names() {
    std::vector<std::string> names{"date", "secID", "timeTag"};
    for (auto group : group_names) {
        for (auto side : {"bid", "ask"}) {
            for (auto measure : {"vol", "amt", "cnt"}) {
                names.push_back(std::string(group) + "_" + side + "_" + measure);
            }
        }
    }
    return names;
}

inline int time_tag(int row) {
    if (row == 240) return 4821;
    return row <= 120 ? row * 20 : 2401 + (row - 120) * 20;
}

// Both streams use the containing frame, irrespective of message lateness.
// The opening frame is split separately; 13:00 contributes to row 13:01.
// The entire final frame belongs to 15:01, never to its messages' minutes.
inline int frame_window(int64_t frame_time) {
    if (frame_time == am_open) return 0;
    if (frame_time > am_open && frame_time <= am_close) {
        return static_cast<int>((frame_time - am_open + minute - 1) / minute);
    }
    if (frame_time >= pm_open && frame_time <= auction_open) {
        return 120 + std::max(1, static_cast<int>((frame_time - pm_open + minute - 1) / minute));
    }
    if (frame_time == closing_frame) return 240;
    return -1;
}

inline int completed_row(int64_t frame_time) {
    if (frame_time % minute != 0 || frame_time == pm_open) return -1;
    return frame_window(frame_time);
}

inline std::array<bool, cancel_groups> cancel_matches(int64_t lifetime) {
    // Positive multiples only: 0 seconds is not an algo cancellation lifetime.
    const int64_t multiple = (lifetime + 3 * second / 2) / (3 * second);
    const bool triples = multiple >= 1 &&
        std::abs(lifetime - multiple * 3 * second) <= tolerance;
    return {
        std::abs(lifetime - second) <= tolerance,
        std::abs(lifetime - 5 * second) <= tolerance,
        triples && multiple <= 20,
        triples
    };
}

inline bool periodic_match(int64_t t, int64_t period, int64_t error) {
    const int64_t anchor = ((t + period / 2) / period) * period;
    return std::abs(t - anchor) <= error;
}

// Message time selects groups only. No group can choose an output row.
inline std::array<bool, trade_groups> trade_matches(int64_t t) {
    const int64_t offset = t % minute;
    return {
        periodic_match(t, second, tolerance),
        periodic_match(t, 3 * second, tolerance),
        periodic_match(t, 15 * second, 500000000LL),
        offset >= 30 * second && offset <= 31 * second,
        offset <= second
    };
}

inline double cancellation_price(double price, double bid, double ask,
                                 int64_t bid_qty, int64_t ask_qty) {
    if (price != 0) return price;
    if (std::isfinite(bid) && std::isfinite(ask) && bid > 0 && ask > bid &&
        bid_qty > 0 && ask_qty > 0) {
        return (bid + ask) * 0.5;
    }
    return nan;
}

struct Order {
    int64_t time = 0;
    int64_t remaining = 0;
};

struct TradeCounts {
    int row = -1;
    std::array<std::unordered_set<uint64_t>, 2> ids;

    bool insert(int target, int side, uint64_t id) {
        if (row != target) {
            for (auto &set : ids) set.clear();
            row = target;
        }
        return ids[side].insert(id).second;
    }
};

struct Instrument {
    std::unordered_map<uint64_t, Order> orders;
    std::array<TradeCounts, trade_groups> counts;
    uint64_t max_order_id = 0;

    void add_order(uint64_t id, int64_t t, int64_t qty, bool shanghai) {
        // SH may restate original IDs at 15:00; do not replace their birth time.
        const bool restated = shanghai && t >= market_close && id <= max_order_id;
        max_order_id = std::max(max_order_id, id);
        if (restated) return;
        auto &order = orders[id];
        order.time = t;
        order.remaining += qty;
        if (order.remaining == 0) orders.erase(id);
    }

    void reduce(uint64_t id, int64_t qty) {
        // A trade can precede its order in the feed. A negative balance is a
        // pending deduction, combined with the original quantity on arrival.
        auto &order = orders[id];
        order.remaining -= qty;
        if (order.remaining == 0) orders.erase(id);
    }
};

class Features {
public:
    void start(uint32_t date, const std::vector<bool> &shanghai) {
        date_ = date;
        shanghai_ = shanghai;
        instruments_ = shanghai.size();
        bars_.assign(row_count * instruments_, {});
        states_.clear();
        states_.resize(instruments_);
    }

    void on_mbo(const CsMboEvent *ev) {
        const int frame_row = frame_window(ev->exchtime);
        if (frame_row < 0) return;
        using O = CsMboEvent::OrderFldType;
        using C = CsMboEvent::CancelFldType;
        using T = CsMboEvent::TradeFldType;
        const auto *oc = CsMboUtils::get_fld<O::Cnt>(ev);
        const auto *ot = CsMboUtils::get_fld<O::Exchtime>(ev);
        const auto *oi = CsMboUtils::get_fld<O::OrderId>(ev);
        const auto *oq = CsMboUtils::get_fld<O::Qty>(ev);
        const auto *cc = CsMboUtils::get_fld<C::Cnt>(ev);
        const auto *ct = CsMboUtils::get_fld<C::Exchtime>(ev);
        const auto *ci = CsMboUtils::get_fld<C::OrderId>(ev);
        const auto *cq = CsMboUtils::get_fld<C::Qty>(ev);
        const auto *cp = CsMboUtils::get_fld<C::Price>(ev);
        const auto *cs = CsMboUtils::get_fld<C::Side>(ev);
        const auto *cbp = CsMboUtils::get_fld<C::BidPrice>(ev);
        const auto *cap = CsMboUtils::get_fld<C::AskPrice>(ev);
        const auto *cbv = CsMboUtils::get_fld<C::BidSize>(ev);
        const auto *cav = CsMboUtils::get_fld<C::AskSize>(ev);
        const auto *tc = CsMboUtils::get_fld<T::Cnt>(ev);
        const auto *tt = CsMboUtils::get_fld<T::Exchtime>(ev);
        const auto *tq = CsMboUtils::get_fld<T::Qty>(ev);
        const auto *tp = CsMboUtils::get_fld<T::Price>(ev);
        const auto *ts = CsMboUtils::get_fld<T::Side>(ev);
        const auto *tb = CsMboUtils::get_fld<T::BidId>(ev);
        const auto *ta = CsMboUtils::get_fld<T::AskId>(ev);

        for (size_t ins = 0; ins < instruments_; ++ins) {
            auto &state = states_[ins];
            // Only the first frame has two buckets. Finish its pre-open state
            // before registering any post-open orders or executions.
            const int parts = frame_row == 0 ? 2 : 1;
            for (int part = 0; part < parts; ++part) {
                const int row = frame_row == 0 ? part : frame_row;
                const auto included = [&](int64_t t) {
                    return frame_row != 0 || (part == 0 ? t < am_open : t >= am_open);
                };
                // Streams are separate: register this bucket's orders first.
                for (uint32_t j = 0; j < oc[ins]; ++j) {
                    if (!included(ot[ins][j])) continue;
                    state.add_order(oi[ins][j], ot[ins][j], oq[ins][j], shanghai_[ins]);
                }
                for (uint32_t j = 0; j < cc[ins]; ++j) {
                    if (!included(ct[ins][j])) continue;
                    const int64_t lifetime = ct[ins][j] - state.orders.at(ci[ins][j]).time;
                    const auto matches = cancel_matches(lifetime);
                    const int side = cs[ins][j] == Side::BID ? 0 : 1;
                    const double price = cancellation_price(cp[ins][j], cbp[ins][j],
                        cap[ins][j], cbv[ins][j], cav[ins][j]);
                    for (int group = 0; group < cancel_groups; ++group) {
                        if (matches[group]) add(row, ins, group, side, price, cq[ins][j], true);
                    }
                    state.reduce(ci[ins][j], cq[ins][j]);
                }
                for (uint32_t j = 0; j < tc[ins]; ++j) {
                    if (!included(tt[ins][j])) continue;
                    if (!is_auction(row, ins)) {
                        const auto matches = trade_matches(tt[ins][j]);
                        const int side = ts[ins][j] == Side::BID ? 0 : 1;
                        const uint64_t aggressor = side == 0 ? tb[ins][j] : ta[ins][j];
                        for (int group = 0; group < trade_groups; ++group) {
                            if (matches[group]) {
                                const bool first = state.counts[group].insert(row, side, aggressor);
                                add(row, ins, group + cancel_groups, side, tp[ins][j], tq[ins][j], first);
                            }
                        }
                    }
                    // Both legs change inventory, even during auctions.
                    state.reduce(tb[ins][j], tq[ins][j]);
                    state.reduce(ta[ins][j], tq[ins][j]);
                }
            }
        }
    }

    std::array<double, feature_count> result(int row, size_t ins) const {
        auto values = bars_[row * instruments_ + ins];
        if (row == 238 || row == 239) {
            values.fill(nan);
        } else if (is_auction(row, ins)) {
            std::fill(values.begin() + cancel_groups * 6, values.end(), nan);
        }
        return values;
    }

private:
    bool is_auction(int row, size_t ins) const {
        return row == 0 || (row == 240 && !(shanghai_[ins] && date_ < 20180820));
    }

    void add(int row, size_t ins, int group, int side, double price, int64_t qty, bool first) {
        auto &bar = bars_[row * instruments_ + ins];
        const int base = group * 6 + side * 3;
        bar[base] += qty;
        bar[base + 1] += price * qty;
        bar[base + 2] += first;
    }

    uint32_t date_ = 0;
    size_t instruments_ = 0;
    std::vector<bool> shanghai_;
    std::vector<std::array<double, feature_count>> bars_;
    std::vector<Instrument> states_;
};

} // namespace mbo::algo
