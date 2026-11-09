#pragma once

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <limits>
#include <string_view>
#include <tuple>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include <wolverine/event.hpp>
#include <wolverine/event_traits.hpp>

namespace mbo::base {

using namespace cfi::wolverine;

inline constexpr double nan = std::numeric_limits<double>::quiet_NaN();
inline constexpr int64_t second = 1000000000LL;
inline constexpr int64_t minute = 60 * second;
inline constexpr int64_t am_open = 34200 * second;
inline constexpr int64_t am_close = 41400 * second;
inline constexpr int64_t pm_open = 46800 * second;
inline constexpr int64_t auction_open = 53820 * second;
inline constexpr int64_t market_close = 54000 * second;
inline constexpr int64_t closing_frame = 54060 * second;
inline constexpr int row_count = 241;
inline constexpr int feature_count = 26;

enum Feature {
    Open, High, Low, Close, Vwap,
    TradeVol, TradeAmt, TradeCnt,
    BidOrderVol, BidOrderAmt, BidOrderCnt,
    AskOrderVol, AskOrderAmt, AskOrderCnt,
    BidCancelVol, BidCancelAmt, BidCancelCnt,
    AskCancelVol, AskCancelAmt, AskCancelCnt,
    BidTradeVol, BidTradeAmt, BidTradeCnt,
    AskTradeVol, AskTradeAmt, AskTradeCnt
};

inline constexpr std::array<std::string_view, feature_count + 3> columns = {
    "date", "secID", "timeTag", "open", "high", "low", "close", "vwap",
    "trade_vol", "trade_amt", "trade_cnt",
    "bid_order_vol", "bid_order_amt", "bid_order_cnt",
    "ask_order_vol", "ask_order_amt", "ask_order_cnt",
    "bid_cancel_vol", "bid_cancel_amt", "bid_cancel_cnt",
    "ask_cancel_vol", "ask_cancel_amt", "ask_cancel_cnt",
    "bid_trade_vol", "bid_trade_amt", "bid_trade_cnt",
    "ask_trade_vol", "ask_trade_amt", "ask_trade_cnt"
};

// Rows 238/239 are NaN placeholders. The entire 15:01 frame belongs to row 240.
inline int window(int64_t t) {
    if (t == am_open) return 0;
    if (t > am_open && t <= am_close) {
        return static_cast<int>((t - am_open + minute - 1) / minute);
    }
    if (t >= pm_open && t <= auction_open) {
        return 120 + std::max(1, static_cast<int>((t - pm_open + minute - 1) / minute));
    }
    if (t == closing_frame) return 240;
    return -1;
}

inline int time_tag(int row) {
    if (row <= 120) return row * 20;
    if (row < 240) return 2401 + (row - 120) * 20;
    return 4821;
}

inline int completed_row(int64_t frame_time) {
    if (frame_time % minute != 0 || frame_time == pm_open) return -1;
    return window(frame_time);
}

inline bool valid_price(double price) {
    return std::isfinite(price) && price > 0;
}

struct FrameFills {
    int64_t quantity = 0;
    double amount = 0;
    double last_price = nan;
    int64_t last_time = 0;
    uint64_t last_localtime = 0;

    void add(double price, int64_t qty, int64_t time, uint64_t localtime) {
        // Equal timestamps retain the last occurrence in the original trade stream.
        if (quantity == 0 || std::tie(time, localtime) >= std::tie(last_time, last_localtime)) {
            last_price = price;
            last_time = time;
            last_localtime = localtime;
        }
        quantity += qty;
        amount += price * qty;
    }
};

struct OrderValue {
    double amount;
    double remainder_price;
};

inline OrderValue order_value(double native_price, int64_t quantity,
    double own_quote, const FrameFills &fills) {
    if (native_price != 0) return {native_price * quantity, native_price};
    if (fills.quantity == 0) return {own_quote * quantity, own_quote};
    const double amount = fills.amount + (quantity - fills.quantity) * fills.last_price;
    return {amount, fills.last_price};
}

struct Bar {
    std::array<double, feature_count> values{};
    bool has_trade = false;

    Bar() {
        std::fill_n(values.begin(), 5, nan);
    }

    // Called for every raw execution in original stream order, across frames.
    // Aggressor deduplication affects counts only, never these price updates.
    void execution(double price) {
        if (!has_trade) {
            values[Open] = price;
            values[High] = price;
            values[Low] = price;
            has_trade = true;
        } else {
            values[High] = std::max(values[High], price);
            values[Low] = std::min(values[Low], price);
        }
        values[Close] = price;
    }

    void flow(int base, double price, int64_t qty, bool count = true) {
        flow_amount(base, price * qty, qty, count);
    }

    void flow_amount(int base, double amount, int64_t qty, bool count = true) {
        values[base] += qty;
        values[base + 1] += amount;
        values[base + 2] += count;
    }
};

struct OrderState {
    double remainder_price;
    int64_t remaining;
};

struct InstrumentState {
    std::array<std::unordered_set<uint64_t>, 2> aggressors;
    std::unordered_map<uint64_t, OrderState> orders;
    std::array<double, 2> last_quote{nan, nan};
    uint64_t max_order_id = 0;

    void reduce(uint64_t id, int64_t qty) {
        const auto at = orders.find(id);
        if (at == orders.end()) return;
        at->second.remaining -= qty;
        if (at->second.remaining == 0) orders.erase(at);
    }
};

template <typename Fields, typename F>
Fields quote_fields(const CsMboEvent *ev) {
    Fields fields{};
    fields.cnt = CsMboUtils::get_fld<F::Cnt>(ev);
    fields.exchtime = CsMboUtils::get_fld<F::Exchtime>(ev);
    fields.localtime = CsMboUtils::get_fld<F::Localtime>(ev);
    fields.price = CsMboUtils::get_fld<F::Price>(ev);
    fields.qty = CsMboUtils::get_fld<F::Qty>(ev);
    fields.side = CsMboUtils::get_fld<F::Side>(ev);
    fields.orderid = CsMboUtils::get_fld<F::OrderId>(ev);
    fields.bid_price = CsMboUtils::get_fld<F::BidPrice>(ev);
    fields.ask_price = CsMboUtils::get_fld<F::AskPrice>(ev);
    fields.bid_size = CsMboUtils::get_fld<F::BidSize>(ev);
    fields.ask_size = CsMboUtils::get_fld<F::AskSize>(ev);
    return fields;
}

class Features {
public:
    void start(uint32_t date, const std::vector<bool> &shanghai) {
        date_ = date;
        shanghai_ = shanghai;
        instruments_ = shanghai.size();
        bars_.assign(row_count * instruments_, Bar{});
        states_.clear();
        states_.resize(instruments_);
        current_mbo_row_ = -1;
    }

    const Bar &bar(int row, size_t ins) const {
        return bars_[row * instruments_ + ins];
    }

    size_t instruments() const { return instruments_; }

    void on_mbo(const CsMboEvent *ev) {
        const int row = window(ev->exchtime);
        if (row < 0 || row == 238 || row == 239) return;
        // The first frame already contributes continuous trades to row 1.
        // Keep their IDs when the subsequent 09:30:03 frame arrives.
        const int counting_row = std::max(1, row);
        if (counting_row != current_mbo_row_) {
            for (auto &state : states_) {
                for (auto &ids : state.aggressors) ids.clear();
            }
            current_mbo_row_ = counting_row;
        }

        const auto orders = quote_fields<CsMboEvent::Order, CsMboEvent::OrderFldType>(ev);
        const auto cancels = quote_fields<CsMboEvent::Cancel, CsMboEvent::CancelFldType>(ev);
        using T = CsMboEvent::TradeFldType;
        const auto *trade_cnt = CsMboUtils::get_fld<T::Cnt>(ev);
        const auto *trade_time = CsMboUtils::get_fld<T::Exchtime>(ev);
        const auto *trade_localtime = CsMboUtils::get_fld<T::Localtime>(ev);
        const auto *trade_price = CsMboUtils::get_fld<T::Price>(ev);
        const auto *trade_qty = CsMboUtils::get_fld<T::Qty>(ev);
        const auto *trade_side = CsMboUtils::get_fld<T::Side>(ev);
        const auto *trade_bidid = CsMboUtils::get_fld<T::BidId>(ev);
        const auto *trade_askid = CsMboUtils::get_fld<T::AskId>(ev);
        for (size_t ins = 0; ins < instruments_; ++ins) {
            auto &state = states_[ins];
            const auto process = [&](int output_row, int part) {
                const auto included = [part](int64_t time) {
                    return part == 0 || (part == 1 ? time < am_open : time >= am_open);
                };
                auto &b = bars_[output_row * instruments_ + ins];
                std::unordered_map<uint64_t, FrameFills> fills;
                for (uint32_t j = 0; j < orders.cnt[ins]; ++j) {
                    if (included(orders.exchtime[ins][j]) && orders.price[ins][j] == 0) {
                        fills.try_emplace(orders.orderid[ins][j]);
                    }
                }
                // Both legs belong to orders; aggressor Side must not filter valuation.
                for (uint32_t j = 0; j < trade_cnt[ins]; ++j) {
                    if (!included(trade_time[ins][j])) continue;
                    for (uint64_t id : {trade_bidid[ins][j], trade_askid[ins][j]}) {
                        const auto at = fills.find(id);
                        if (at != fills.end()) {
                            at->second.add(trade_price[ins][j], trade_qty[ins][j],
                                trade_time[ins][j], trade_localtime[ins][j]);
                        }
                    }
                }
                for (uint32_t j = 0; j < orders.cnt[ins]; ++j) {
                    if (!included(orders.exchtime[ins][j])) continue;
                    // Quote history follows the order stream, including nonzero orders
                    // and either order side. Cancels/trades never seed this fallback.
                    const std::array<double, 2> quotes{orders.bid_price[ins][j], orders.ask_price[ins][j]};
                    for (int side = 0; side < 2; ++side) {
                        if (valid_price(quotes[side])) state.last_quote[side] = quotes[side];
                    }
                    const auto id = orders.orderid[ins][j];
                    const bool restated = shanghai_[ins] &&
                        orders.exchtime[ins][j] >= market_close && id <= state.max_order_id;
                    state.max_order_id = std::max(state.max_order_id, id);
                    if (restated) continue;
                    const int side = orders.side[ins][j] == Side::BID ? 0 : 1;
                    const auto at = fills.find(id);
                    const FrameFills executions = at == fills.end() ? FrameFills{} : at->second;
                    const auto value = order_value(orders.price[ins][j], orders.qty[ins][j],
                        state.last_quote[side], executions);
                    b.flow_amount(side == 0 ? BidOrderVol : AskOrderVol, value.amount, orders.qty[ins][j]);
                    state.orders.insert_or_assign(id, OrderState{value.remainder_price, orders.qty[ins][j]});
                }
                for (uint32_t j = 0; j < cancels.cnt[ins]; ++j) {
                    if (!included(cancels.exchtime[ins][j])) continue;
                    const auto id = cancels.orderid[ins][j];
                    // Preserve the residual valuation established in the entry frame.
                    // Neither the cancel quote nor later executions reprice this amount.
                    const auto at = state.orders.find(id);
                    const double price = at == state.orders.end() ? nan : at->second.remainder_price;
                    const int base = cancels.side[ins][j] == Side::BID ? BidCancelVol : AskCancelVol;
                    b.flow(base, price, cancels.qty[ins][j]);
                    state.reduce(id, cancels.qty[ins][j]);
                }
                for (uint32_t j = 0; j < trade_cnt[ins]; ++j) {
                    if (!included(trade_time[ins][j])) continue;
                    const double p = trade_price[ins][j];
                    const auto qty = trade_qty[ins][j];
                    b.execution(p);
                    if (is_auction(output_row, ins)) {
                        b.flow(TradeVol, p, qty);
                    } else {
                        const bool bid = trade_side[ins][j] == Side::BID;
                        const uint64_t id = bid ? trade_bidid[ins][j] : trade_askid[ins][j];
                        const bool first = state.aggressors[bid ? 0 : 1].insert(id).second;
                        b.flow(TradeVol, p, qty, first);
                        b.flow(bid ? BidTradeVol : AskTradeVol, p, qty, first);
                    }
                    state.reduce(trade_bidid[ins][j], qty);
                    state.reduce(trade_askid[ins][j], qty);
                }
            };
            // An opening order cannot be valued with executions from the 09:31 part.
            // Quote history and stored order values likewise advance in two stages.
            if (row == 0) {
                process(0, 1);
                process(1, 2);
            } else {
                process(row, 0);
            }
        }
    }

    std::array<double, feature_count> result(int row, size_t ins) const {
        auto values = bar(row, ins).values;
        if (row == 238 || row == 239) {
            values.fill(nan);
            return values;
        }
        values[Vwap] = values[TradeVol] > 0 ? values[TradeAmt] / values[TradeVol] : nan;
        for (int col = Open; col <= Close; ++col) {
            values[col] = std::round(values[col] * 1000.0) / 1000.0;
        }
        if (is_auction(row, ins)) {
            std::fill(values.begin() + BidTradeVol, values.end(), nan);
        }
        return values;
    }

private:
    bool is_auction(int row, size_t ins) const {
        return row == 0 || (row == 240 && !(shanghai_[ins] && date_ < 20180820));
    }

    uint32_t date_ = 0;
    size_t instruments_ = 0;
    int current_mbo_row_ = -1;
    std::vector<bool> shanghai_;
    std::vector<Bar> bars_;
    std::vector<InstrumentState> states_;
};

} // namespace mbo::base
