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

#include "../base/features.hpp"

namespace mbo::identity {

using namespace cfi::wolverine;

inline constexpr int64_t second = 1000000000LL;
inline constexpr int64_t minute = 60 * second;
inline constexpr int64_t am_open = 34200 * second;
inline constexpr int64_t am_close = 41400 * second;
inline constexpr int64_t pm_open = 46800 * second;
inline constexpr int64_t continuous_end = 53820 * second; // 14:57:00
inline constexpr int64_t replace_window = 50000000LL;     // 50 ms
inline constexpr int row_count = 241;
inline constexpr double nan = std::numeric_limits<double>::quiet_NaN();

// Seven mutually exclusive price/size classes and one cancel-replace overlay.
enum Cell { FitCmp, FitRnd, Sweep, PegCmp, PegRnd, AwayCmp, AwayRnd, cell_count };
inline constexpr int Replace = cell_count;
inline constexpr int group_count = cell_count + 1;
inline constexpr int feature_count = group_count * 2 * 2;

inline constexpr std::array<std::string_view, group_count> group_names = {
    "fitcmp", "fitrnd", "sweep", "pegcmp", "pegrnd", "awaycmp", "awayrnd",
    "replace"
};

inline std::vector<std::string> column_names() {
    std::vector<std::string> names{"date", "secID", "timeTag"};
    for (auto group : group_names) {
        for (auto side : {"buy", "sell"}) {
            for (auto measure : {"vol", "cnt"}) {
                names.push_back(std::string("idt_") + std::string(group) + "_" + side + "_" + measure);
            }
        }
    }
    return names;
}

inline int time_tag(int row) {
    return base::time_tag(row);
}

// Opening continuous messages join 09:31. The final frame is row 240; whether
// it is a continuous session depends on the stock's exchange and trading date.
inline int frame_window(int64_t t) {
    const int row = base::window(t);
    return row == 0 ? 1 : row;
}

inline bool continuous(int64_t t) {
    return (t >= am_open && t <= am_close) || (t >= pm_open && t <= continuous_end);
}

using base::valid_price;

struct Order {
    int64_t time = 0;
    int64_t remaining = 0;
    uint8_t cell = cell_count; // Missing estimated price: no price/size class.
    bool replace = false;
};

// Price is the native nonzero price or base's estimated whole-order amount / qty.
// Quotes and size still come from the original order message.
inline Order classify(int64_t t, double price, int64_t qty, bool buy,
    double bp, int64_t bv, double ap, int64_t av) {
    Order order;
    order.time = t;
    order.remaining = qty;
    if (!valid_price(price)) return order;
    const double own = buy ? bp : ap;
    const double opposite = buy ? ap : bp;
    const int64_t opposite_qty = buy ? av : bv;
    const bool marketable = valid_price(opposite) && (buy ? price >= opposite : price <= opposite);
    const bool round = qty % 500 == 0;
    if (marketable) {
        order.cell = qty <= opposite_qty ? (round ? FitRnd : FitCmp) : Sweep;
    } else {
        const bool pegged = !valid_price(own) || (buy ? price >= own : price <= own);
        order.cell = pegged ? (round ? PegRnd : PegCmp) : (round ? AwayRnd : AwayCmp);
    }
    return order;
}

struct Cancelled {
    int64_t time;
    int64_t qty;
    bool buy;
    bool used;
};

struct Instrument {
    std::unordered_map<uint64_t, Order> orders;
    std::vector<Cancelled> cancels;
    std::array<double, 2> last_quote{nan, nan};
    std::array<std::unordered_set<uint64_t>, 2> counted;
    uint64_t max_order_id = 0;

    void reduce(uint64_t id, int64_t qty) {
        const auto position = orders.find(id);
        if (position == orders.end()) return;
        position->second.remaining -= qty;
        if (position->second.remaining <= 0) orders.erase(position);
    }

    // A strategic cancel is later than its order's submission tick; same-tick cancels
    // are exchange removals of unfilled market-type remainders. Only continuous-session
    // orders are tracked, so cancels of auction leftovers never start a replacement.
    void remember_cancel(int64_t t, uint64_t id, int64_t qty, bool buy) {
        const auto position = orders.find(id);
        if (position == orders.end() || t <= position->second.time) return;
        cancels.push_back({t, qty, buy, false});
    }

    // Fast cancel-replace: the latest unused strategic cancel on the same side with the
    // same quantity, at most 50 ms before the new order (same 10 ms tick allowed).
    bool replaces(int64_t t, int64_t qty, bool buy) {
        for (auto it = cancels.rbegin(); it != cancels.rend(); ++it) {
            if (it->time > t) continue;
            if (t - it->time > replace_window) break;
            if (!it->used && it->buy == buy && it->qty == qty) {
                it->used = true;
                return true;
            }
        }
        return false;
    }

    void expire(int64_t now) {
        const auto keep = std::find_if(cancels.begin(), cancels.end(), [&](const Cancelled &c) {
            return now - c.time <= 4 * second;
        });
        cancels.erase(cancels.begin(), keep);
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
        counting_row_ = -1;
    }

    void on_mbo(const CsMboEvent *ev) {
        const int row = frame_window(ev->exchtime);
        if (row < 0) return;
        if (row != counting_row_) {
            for (auto &state : states_) {
                for (auto &ids : state.counted) ids.clear();
            }
            counting_row_ = row;
        }
        using O = CsMboEvent::OrderFldType;
        using C = CsMboEvent::CancelFldType;
        using T = CsMboEvent::TradeFldType;
        const auto *oc = CsMboUtils::get_fld<O::Cnt>(ev);
        const auto *ot = CsMboUtils::get_fld<O::Exchtime>(ev);
        const auto *oi = CsMboUtils::get_fld<O::OrderId>(ev);
        const auto *op = CsMboUtils::get_fld<O::Price>(ev);
        const auto *oq = CsMboUtils::get_fld<O::Qty>(ev);
        const auto *os = CsMboUtils::get_fld<O::Side>(ev);
        const auto *obp = CsMboUtils::get_fld<O::BidPrice>(ev);
        const auto *obv = CsMboUtils::get_fld<O::BidSize>(ev);
        const auto *oap = CsMboUtils::get_fld<O::AskPrice>(ev);
        const auto *oav = CsMboUtils::get_fld<O::AskSize>(ev);
        const auto *cc = CsMboUtils::get_fld<C::Cnt>(ev);
        const auto *ct = CsMboUtils::get_fld<C::Exchtime>(ev);
        const auto *ci = CsMboUtils::get_fld<C::OrderId>(ev);
        const auto *cq = CsMboUtils::get_fld<C::Qty>(ev);
        const auto *cs = CsMboUtils::get_fld<C::Side>(ev);
        const auto *tc = CsMboUtils::get_fld<T::Cnt>(ev);
        const auto *tt = CsMboUtils::get_fld<T::Exchtime>(ev);
        const auto *tl = CsMboUtils::get_fld<T::Localtime>(ev);
        const auto *tp = CsMboUtils::get_fld<T::Price>(ev);
        const auto *tq = CsMboUtils::get_fld<T::Qty>(ev);
        const auto *tb = CsMboUtils::get_fld<T::BidId>(ev);
        const auto *ta = CsMboUtils::get_fld<T::AskId>(ev);

        for (size_t ins = 0; ins < instruments_; ++ins) {
            if (row == 240 && !continuous_close(ins)) continue;
            auto &state = states_[ins];
            const auto process = [&](int part) {
                const auto included = [part](int64_t t) {
                    return part == 0 || (part == 1 ? t < am_open : t >= am_open);
                };
                const auto eligible = [row](int64_t t) {
                    return row == 240 || continuous(t);
                };
                std::unordered_map<uint64_t, base::FrameFills> fills;
                for (uint32_t j = 0; j < oc[ins]; ++j) {
                    if (included(ot[ins][j]) && op[ins][j] == 0) fills.try_emplace(oi[ins][j]);
                }
                // Match both execution legs, using the same first-frame split as base.
                for (uint32_t j = 0; j < tc[ins]; ++j) {
                    if (!included(tt[ins][j])) continue;
                    for (uint64_t id : {tb[ins][j], ta[ins][j]}) {
                        const auto at = fills.find(id);
                        if (at != fills.end()) at->second.add(tp[ins][j], tq[ins][j], tt[ins][j], tl[ins][j]);
                    }
                }
                std::vector<uint32_t> registered;
                for (uint32_t j = 0; j < oc[ins]; ++j) {
                    if (!included(ot[ins][j])) continue;
                    // All raw orders, including pre-open/nonzero/opposite-side orders,
                    // advance base's quote history in original order-stream order.
                    const std::array<double, 2> quotes{obp[ins][j], oap[ins][j]};
                    for (int side = 0; side < 2; ++side) {
                        if (valid_price(quotes[side])) state.last_quote[side] = quotes[side];
                    }
                    const auto id = oi[ins][j];
                    const bool restated = shanghai_[ins] && ot[ins][j] >= base::market_close &&
                        id <= state.max_order_id;
                    state.max_order_id = std::max(state.max_order_id, id);
                    if (restated || !eligible(ot[ins][j])) continue;
                    const int side = os[ins][j] == Side::BID ? 0 : 1;
                    double price = op[ins][j];
                    if (price == 0) {
                        const auto value = base::order_value(0, oq[ins][j], state.last_quote[side], fills.at(id));
                        price = value.amount / oq[ins][j];
                    }
                    state.orders[id] = classify(ot[ins][j], price, oq[ins][j], side == 0,
                        obp[ins][j], obv[ins][j], oap[ins][j], oav[ins][j]);
                    registered.push_back(j);
                }
                for (uint32_t j = 0; j < cc[ins]; ++j) {
                    if (!included(ct[ins][j])) continue;
                    if (eligible(ct[ins][j])) {
                        state.remember_cancel(ct[ins][j], ci[ins][j], cq[ins][j], cs[ins][j] == Side::BID);
                    }
                    state.reduce(ci[ins][j], cq[ins][j]);
                }
                for (uint32_t j : registered) {
                    if (state.replaces(ot[ins][j], oq[ins][j], os[ins][j] == Side::BID)) {
                        const auto position = state.orders.find(oi[ins][j]);
                        if (position != state.orders.end()) position->second.replace = true;
                    }
                }
                auto &bar = bars_[row * instruments_ + ins];
                for (uint32_t j = 0; j < tc[ins]; ++j) {
                    if (!included(tt[ins][j]) || !eligible(tt[ins][j])) continue;
                    for (const auto &[id, side] : {std::pair{tb[ins][j], 0}, std::pair{ta[ins][j], 1}}) {
                        const auto position = state.orders.find(id);
                        if (position == state.orders.end()) continue;
                        const auto &order = position->second;
                        const bool first = state.counted[side].insert(id).second;
                        if (order.cell < cell_count) add(bar, order.cell, side, tq[ins][j], first);
                        if (order.replace) add(bar, Replace, side, tq[ins][j], first);
                    }
                    state.reduce(tb[ins][j], tq[ins][j]);
                    state.reduce(ta[ins][j], tq[ins][j]);
                }
            };
            if (ev->exchtime == am_open) {
                process(1);
                process(2);
            } else {
                process(0);
            }
            state.expire(ev->exchtime);
        }
    }

    std::array<double, feature_count> result(int row, size_t ins) const {
        auto values = bars_[row * instruments_ + ins];
        if (row == 0 || row == 238 || row == 239 || (row == 240 && !continuous_close(ins))) {
            values.fill(nan);
        }
        return values;
    }

private:
    bool continuous_close(size_t ins) const {
        return shanghai_[ins] && date_ < 20180820;
    }

    static void add(std::array<double, feature_count> &bar, int group, int side, int64_t qty, bool first) {
        const int offset = (group * 2 + side) * 2;
        bar[offset] += qty;
        bar[offset + 1] += first;
    }

    uint32_t date_ = 0;
    size_t instruments_ = 0;
    int counting_row_ = -1;
    std::vector<bool> shanghai_;
    std::vector<std::array<double, feature_count>> bars_;
    std::vector<Instrument> states_;
};

} // namespace mbo::identity
