#pragma once

#include "fields.hpp"
#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <limits>
#include <map>
#include <string>
#include <unordered_map>
#include <vector>

namespace feature::mbo {

inline constexpr int64_t second = 1000000000LL;
inline constexpr int64_t minute = 60 * second;
inline constexpr int64_t opening = 34200 * second;
inline constexpr double nan = std::numeric_limits<double>::quiet_NaN();
using Values = std::array<double, field_count>;

inline int64_t trading_clock(int64_t t) {
    return t - std::clamp(t - 41400 * second, int64_t(0), 5400 * second);
}

inline int output_row(int64_t t) {
    if (t % minute != 0) return -1;
    if (t >= opening && t <= 41400 * second) return (t - opening) / minute;
    if (t > 46800 * second && t <= 53820 * second) return 120 + (t - 46800 * second) / minute;
    return t == 54060 * second ? 240 : -1;
}

inline int time_tag(int row) {
    if (row == 240) return 4821;
    return row <= 120 ? row * 20 : 2401 + (row - 120) * 20;
}

inline int field_id(const std::string &name) {
    const auto at = std::lower_bound(field_names.begin(), field_names.end(), name);
    return at != field_names.end() && *at == name ? at - field_names.begin() : -1;
}

template <size_t N>
using Indices = std::array<int, N>;

template <size_t N>
Indices<N> indices(const std::string &prefix, const std::array<const char *, N> &measures,
                   const std::string &suffix = "") {
    Indices<N> out{};
    for (size_t i = 0; i < N; ++i) out[i] = field_id(prefix + measures[i] + suffix);
    return out;
}

inline constexpr std::array<const char *, 3> m3 = {"ct", "size", "amt"};
inline constexpr std::array<const char *, 4> m4 = {"ct", "size", "amt", "sqsize"};
inline constexpr std::array<const char *, 5> m5 = {"ct", "size", "amt", "sqsize", "sqamt"};
inline constexpr std::array<const char *, 11> m11 = {
    "ct", "size", "amt", "sqsize", "sqamt", "tauct", "tausize", "sqtauct",
    "sqtausize", "logsize", "entsize"
};

struct FieldGroups {
    Indices<11> flow[2][3];
    Indices<4> fast[2][3];
    Indices<5> large_order[2][3];
    Indices<3> large_trade[2][3];
    Indices<3> range[2][2][3];
    Indices<3> cancel_history[2][2];
    Indices<3> young_cancel[2][2];
    Indices<3> passive[2][2];
    Indices<3> periodic[2][2];
    Indices<3> pattern[2][2][5];
    Indices<3> zero[2];
    Indices<7> sweep[2];
    Indices<6> merge[2];
    Indices<2> fill[2];
    Indices<2> improvement[2];
    Indices<2> fill_history[2];
    Indices<3> total[2];
    Indices<2> ages[2];
    Indices<3> young[2][3];
    Indices<4> depth[2][3];
    Indices<2> levels[2][3];

    FieldGroups() {
        const std::array<const char *, 3> limits = {"20bp", "50bp", "100bp"};
        const std::array<const char *, 3> amounts = {"2w", "10w", "50w"};
        const std::array<const char *, 5> patterns = {"1", "10s", "10x", "50x", "111x"};
        const std::array<const char *, 3> age_names = {"5s", "1m", "10m"};
        for (int s = 0; s < 2; ++s) {
            const std::string side = s == 0 ? "b" : "a";
            const std::string trade_side = s == 0 ? "b" : "s";
            for (int k = 0; k < 3; ++k) {
                const std::string prefix = k == 2 ? trade_side + "t" : side + (k == 0 ? "o" : "c");
                flow[s][k] = indices(prefix, m11);
                fast[s][k] = indices(prefix + "f", m4);
            }
            for (int k = 0; k < 3; ++k) {
                large_order[s][k] = indices(side + "o", m5, amounts[k]);
                large_trade[s][k] = indices(trade_side + "t", m3, amounts[k]);
                for (int stream = 0; stream < 2; ++stream) {
                    range[s][stream][k] = indices(side + (stream == 0 ? "o" : "c"),
                        std::array<const char *, 3>{"ct", "size", "sqsize"}, limits[k]);
                }
                young[s][k] = indices(side + "age" + age_names[k], m3);
                const auto bp = std::string(limits[k]);
                depth[s][k] = {field_id(side + "c" + bp + "s"), field_id(side + "v" + bp + "s"),
                              field_id(side + "agect" + bp), field_id(side + "agesize" + bp)};
                const auto level = std::to_string(std::array<int, 3>{2, 5, 10}[k]);
                levels[s][k] = {field_id(side + "c" + level + "s"), field_id(side + "v" + level + "s")};
            }
            for (int k = 0; k < 2; ++k) {
                cancel_history[s][k] = indices(side + "c" + (k == 0 ? "nf" : "pf"), m3);
                const std::string age = k == 0 ? "5s" : "1min";
                young_cancel[s][k] = indices(side + "c", m3, age);
                passive[s][k] = indices(side + "p", m3, age);
                periodic[s][k] = indices(side + "c", m3, k == 0 ? "p1s" : "p3s");
                for (int j = 0; j < 5; ++j) {
                    pattern[s][k][j] = indices((k == 0 ? side + "o" : trade_side + "t") + patterns[j], m3);
                }
            }
            zero[s] = indices(side + "mo", std::array<const char *, 3>{"ct", "size", "sqsize"});
            sweep[s] = indices(trade_side + "tswp",
                std::array<const char *, 7>{"ct", "3ct", "size", "amt", "lvl", "sqlvl", "range"});
            merge[s] = indices(trade_side + "tm",
                std::array<const char *, 6>{"ct", "size", "amt", "sqct", "sqsize", "aggct"});
            fill[s] = indices(trade_side + "t", std::array<const char *, 2>{"fillct", "sqfillct"});
            improvement[s] = indices(side + "o", std::array<const char *, 2>{"ct", "size"}, "0");
            fill_history[s] = indices(side + "c", std::array<const char *, 2>{"filledsize", "fillrsum"});
            total[s] = indices("t" + side, m3);
            ages[s] = indices(side + "age", std::array<const char *, 2>{"ct", "size"});
        }
    }
};

inline const FieldGroups groups;

struct Order {
    int64_t birth = 0;
    int64_t original = 0;
    int64_t remaining = 0;
    int64_t filled = 0;
    double price = 0;
    int side = 0;
    bool zero = false;
    bool cancelled = false;
    bool passive_seen = false;
};

struct TradeGroup {
    double quantity = 0;
    double amount = 0;
};

struct FillRecord {
    uint64_t id;
    double price;
    double quantity;
    int side;
};

struct Segment {
    uint64_t id = 0;
    int side = -1;
    int64_t time = 0;
    double quantity = 0;
    double amount = 0;
    int count = 0;
    std::vector<double> prices;
};

struct Run {
    int side = -1;
    double quantity = 0;
    double amount = 0;
    int count = 0;
};

class Instrument {
public:
    Values cumulative{};
    Values previous{};
    std::unordered_map<uint64_t, Order> orders;
    std::array<std::vector<TradeGroup>, 2> trade_groups;
    uint64_t last_trade_id[2] = {0, 0};
    std::vector<FillRecord> fills;
    Segment segment;
    Run run;
    int previous_side = -1;
    int64_t previous_event[2][3] = {{-1000000000000000000LL, -1000000000000000000LL, -1000000000000000000LL},
                                  {-1000000000000000000LL, -1000000000000000000LL, -1000000000000000000LL}};
    double limitup = 0;
    double limitdown = 0;
    double preclose = 0;
    double close = 0;
    double open = 0;
    double high = 0;
    double low = 0;
    double high_tau = 0;
    double low_tau = 0;
    bool has_trade = false;
    double snapshot_last = 0;
    double snapshot_previous = 0;
    int64_t snapshot_time = -1;
    uint64_t missing_order_events = 0;
    uint64_t duplicate_orders = 0;
    uint64_t negative_remaining = 0;

    template <size_t N>
    void add(const Indices<N> &idx, const std::array<double, N> &weights) {
        for (size_t i = 0; i < N; ++i) if (idx[i] >= 0) cumulative[idx[i]] += weights[i];
    }

    void start(double up, double down) {
        limitup = up;
        limitdown = down;
        preclose = std::trunc((up + down) * 50) / 100;
        close = open = high = low = preclose;
    }

    void set_snapshot(int64_t time, double price) {
        snapshot_previous = snapshot_last;
        snapshot_last = price;
        snapshot_time = time;
    }

    void quantity_pattern(int side, int stream, int64_t quantity, double amount) {
        const double q = quantity;
        const int code = (quantity / 100) % 1000;
        const std::array<bool, 5> include = {quantity == 100, quantity <= 1000,
            quantity > 0 && quantity % 1000 == 0, quantity > 0 && quantity % 5000 == 0,
            code > 0 && code % 111 == 0};
        for (int j = 0; j < (stream == 0 ? 5 : 2); ++j) {
            if (include[j]) add(groups.pattern[side][stream][j], std::array<double, 3>{1, q, amount});
        }
    }

    void flow(int side, int stream, double price, int64_t quantity, double tau,
              int64_t time, double bid, double ask) {
        const double q = quantity;
        const double amount = price * q;
        const double logarithm = std::log(q);
        add(groups.flow[side][stream], std::array<double, 11>{1, q, amount, q * q, price * price * q,
            tau, tau * q, tau * tau, tau * tau * q, logarithm, q * logarithm});
        if (time - previous_event[side][stream] <= 20000000) {
            add(groups.fast[side][stream], std::array<double, 4>{1, q, amount, q * q});
        }
        previous_event[side][stream] = time;
        const double mid = (ask + bid) / 2;
        for (int k = 0; k < 3; ++k) {
            const double distance = std::array<double, 3>{0.002, 0.005, 0.01}[k];
            if (side == 1 ? price <= mid * (1 + distance) : price >= mid * (1 - distance)) {
                add(groups.range[side][stream][k], std::array<double, 3>{1, q, q * q});
            }
        }
    }

    void order(uint64_t id, int side, int64_t time, double native_price, int64_t quantity,
               double bid, double ask, double tau) {
        const double opposite = side == 0 ? ask : bid;
        const double own = side == 0 ? bid : ask;
        const double price = native_price != 0 ? native_price : std::isnan(opposite) ? own : opposite;
        flow(side, 0, price, quantity, tau, time, bid, ask);
        const double q = quantity;
        const double amount = price * q;
        for (int k = 0; k < 3; ++k) {
            if (amount >= std::array<double, 3>{20000, 100000, 500000}[k]) {
                add(groups.large_order[side][k], std::array<double, 5>{1, q, amount, q * q, price * price * q});
            }
        }
        if (native_price == 0) add(groups.zero[side], std::array<double, 3>{1, q, q * q});
        quantity_pattern(side, 0, quantity, amount);
        if (side == 0 ? price > bid : price < ask) {
            add(groups.improvement[side], std::array<double, 2>{1, q});
        }
        auto [at, inserted] = orders.try_emplace(id);
        auto &o = at->second;
        if (!inserted) ++duplicate_orders;
        o = Order{};
        o.birth = time;
        o.original = quantity;
        o.remaining = quantity;
        o.price = price;
        o.side = side;
        o.zero = native_price == 0;
    }

    void cancel(uint64_t id, int side, int64_t time, double native_price, int64_t quantity,
                double bid, double ask, double tau, double previous_frame_close) {
        const double own = side == 0 ? bid : ask;
        // Orders and cancellations precede this frame's trades. A missing
        // same-side quote is valued at the last completed frame's trade price.
        const double price = native_price != 0 ? native_price : std::isnan(own) ? previous_frame_close : own;
        flow(side, 1, price, quantity, tau, time, bid, ask);
        auto at = orders.find(id);
        if (at == orders.end()) { ++missing_order_events; return; }
        auto &o = at->second;
        const double q = quantity;
        const double amount = price * q;
        add(groups.cancel_history[side][o.filled > 0], std::array<double, 3>{1, q, amount});
        add(groups.fill_history[side], std::array<double, 2>{double(o.filled), double(o.filled) / o.original});
        const int64_t age = trading_clock(time) - trading_clock(o.birth);
        for (int k = 0; k < 2; ++k) {
            if (age <= (k == 0 ? 5 : 60) * second) {
                add(groups.young_cancel[side][k], std::array<double, 3>{1, q, amount});
            }
            const int64_t period = (k == 0 ? 1 : 3) * second;
            const int64_t remainder = (time - o.birth) % period;
            if (std::min(remainder, period - remainder) <= 50000000) {
                add(groups.periodic[side][k], std::array<double, 3>{1, q, amount});
            }
        }
        o.remaining -= quantity;
        o.cancelled = true;
    }

    void emit_run() {
        if (run.side < 0) return;
        const double n = run.count;
        add(groups.merge[run.side], std::array<double, 6>{1, run.quantity, run.amount,
            n * n, run.quantity * run.quantity, n});
        run = Run{};
    }

    void finish_segment() {
        if (segment.side < 0) return;
        const int side = segment.side;
        const double q = segment.quantity;
        const double amount = segment.amount;
        std::sort(segment.prices.begin(), segment.prices.end());
        const double range = segment.prices.back() - segment.prices.front();
        const double levels = std::unique(segment.prices.begin(), segment.prices.end()) - segment.prices.begin();
        const bool swept = levels >= 2;
        add(groups.sweep[side], std::array<double, 7>{double(swept), double(levels >= 3),
            swept ? q : 0, swept ? amount : 0, levels, levels * levels, range});
        const double n = segment.count;
        add(groups.fill[side], std::array<double, 2>{n, n * n});
        if (segment.time - previous_event[side][2] <= 20000000) {
            add(groups.fast[side][2], std::array<double, 4>{1, q, amount, q * q});
        }
        previous_event[side][2] = segment.time;
        if (run.side != side) emit_run();
        run.side = side;
        run.quantity += q;
        run.amount += amount;
        ++run.count;
        segment = Segment{};
    }

    void trade_flow(int side, uint64_t id, double price, int64_t quantity, double tau) {
        const bool inserted = trade_groups[side].empty() || last_trade_id[side] != id;
        if (inserted) trade_groups[side].emplace_back();
        last_trade_id[side] = id;
        auto &g = trade_groups[side].back();
        const double q = quantity;
        g.quantity += q;
        g.amount += price * q;
        const auto &idx = groups.flow[side][2];
        add(idx, std::array<double, 11>{double(inserted), q, price * q, 0, price * price * q,
            inserted ? tau : 0, tau * q, inserted ? tau * tau : 0, tau * tau * q, 0, 0});
        fills.push_back({trade_groups[side].size() - 1, price, q, side});
    }

    void trade(uint64_t bid_id, uint64_t ask_id, int side, int64_t time,
               double price, int64_t quantity, int phase, bool first_frame, double tau) {
        const double q = quantity;
        cumulative[f_tradenum] += 1;
        cumulative[f_vol] += q;
        cumulative[f_amt] += price * q;
        cumulative[f_sqamt] += price * price * q;
        cumulative[f_cubamt] += price * price * price * q;
        cumulative[f_pricesum] += price;
        cumulative[f_sqpricesum] += price * price;
        cumulative[f_tauct] += tau;
        cumulative[f_tausize] += tau * q;
        cumulative[f_tauamt] += tau * price * q;
        cumulative[f_taupricesum] += tau * price;
        cumulative[f_sqtauct] += tau * tau;
        cumulative[f_sqtausize] += tau * tau * q;
        if (!has_trade) open = price;
        has_trade = true;
        close = price;
        if (price > high) { high = price; high_tau = tau; }
        if (price < low) { low = price; low_tau = tau; }
        const bool auction = first_frame || phase == 1;
        if (side == 0 || auction) trade_flow(0, bid_id, price, quantity, tau);
        if (side == 1 || auction) trade_flow(1, ask_id, price, quantity, tau);
        if (!auction) {
            if (previous_side >= 0 && previous_side != side) cumulative[f_tflipct] += 1;
            previous_side = side;
            const uint64_t active_id = side == 0 ? bid_id : ask_id;
            if (segment.side != side || segment.id != active_id) {
                finish_segment();
                // A run is emitted in the bucket containing the opposite event.
                if (run.side >= 0 && run.side != side) emit_run();
                segment.side = side;
                segment.id = active_id;
                segment.time = time;
            }
            segment.quantity += q;
            segment.amount += price * q;
            segment.prices.push_back(price);
            ++segment.count;
            const uint64_t passive_id = side == 0 ? ask_id : bid_id;
            auto at = orders.find(passive_id);
            if (at != orders.end()) {
                auto &o = at->second;
                if (!o.passive_seen && !o.cancelled) {
                    const int64_t age = trading_clock(time) - trading_clock(o.birth);
                    for (int k = 0; k < 2; ++k) {
                        if (age >= 0 && age <= (k == 0 ? 5 : 60) * second) {
                            add(groups.passive[1 - side][k], std::array<double, 3>{1, double(o.remaining), o.price * o.remaining});
                        }
                    }
                }
                o.passive_seen = true;
            }
        }
        for (uint64_t id : {bid_id, ask_id}) {
            auto at = orders.find(id);
            if (at == orders.end()) { ++missing_order_events; continue; }
            auto &o = at->second;
            o.remaining -= quantity;
            o.filled += quantity;
            if (o.zero) o.price = price;
        }
    }

    void finish_trade_groups() {
        for (int side = 0; side < 2; ++side) {
            const auto &idx = groups.flow[side][2];
            for (const auto &g : trade_groups[side]) {
                const double q = g.quantity;
                cumulative[idx[3]] += q * q;
                cumulative[idx[9]] += std::log(q);
                cumulative[idx[10]] += q * std::log(q);
                quantity_pattern(side, 1, static_cast<int64_t>(q), g.amount);
                for (int k = 0; k < 3; ++k) {
                    if (g.amount >= std::array<double, 3>{20000, 100000, 500000}[k]) {
                        cumulative[groups.large_trade[side][k][0]] += 1;
                    }
                }
            }
        }
        // Threshold selection is order based; summation preserves fill order.
        for (const auto &fill : fills) {
            const auto &g = trade_groups[fill.side].at(fill.id);
            for (int k = 0; k < 3; ++k) {
                if (g.amount >= std::array<double, 3>{20000, 100000, 500000}[k]) {
                    const auto &idx = groups.large_trade[fill.side][k];
                    cumulative[idx[1]] += fill.quantity;
                    cumulative[idx[2]] += fill.price * fill.quantity;
                }
            }
        }
        for (int side = 0; side < 2; ++side) {
            trade_groups[side].clear();
        }
        fills.clear();
    }

    Values finish(int64_t time) {
        finish_segment();
        finish_trade_groups();
        Values out{};
        for (int f = 0; f < field_count; ++f) out[f] = cumulative[f] - previous[f];
        previous = cumulative;
        out[f_preclose] = preclose;
        out[f_open] = open;
        out[f_close] = close;
        out[f_high] = high;
        out[f_low] = low;
        out[f_hightau] = has_trade ? high_tau : -1;
        out[f_lowtau] = has_trade ? low_tau : -1;
        out[f_snapclose] = snapshot_time < time ? snapshot_last : snapshot_previous;
        out[f_iszdt] = limitup > 0 && limitdown > 0 && (close > limitup - 0.01 || close < limitdown + 0.01);
        out[f_nearzdt] = limitup > 0 && limitdown > 0 && (close > limitup - 0.01 * preclose || close < limitdown + 0.01 * preclose);
        std::map<double, std::array<double, 2>> price_levels[2];
        std::vector<const Order *> active;
        active.reserve(orders.size());
        for (auto it = orders.begin(); it != orders.end();) {
            const auto &o = it->second;
            if (o.remaining <= 0) {
                if (o.remaining < 0) ++negative_remaining;
                it = orders.erase(it);
            } else {
                active.push_back(&o);
                auto &level = price_levels[o.side][o.price];
                level[0] += 1;
                level[1] += o.remaining;
                ++it;
            }
        }
        const bool bid_exists = !price_levels[0].empty();
        const bool ask_exists = !price_levels[1].empty();
        const double bid = bid_exists ? price_levels[0].rbegin()->first : 0;
        const double ask = ask_exists ? price_levels[1].begin()->first : 0;
        const double mid = bid_exists && ask_exists ? (ask + bid) / 2 : bid_exists ? bid : ask_exists ? ask : 0;
        out[f_mid] = mid;
        out[f_spread] = bid_exists && ask_exists ? std::max(ask - bid, 0.01) : 0;
        const double clock = trading_clock(time);
        const double depth_mid = mid;
        const double depth_mid_cent = bid_exists && ask_exists ?
            (std::round(bid * 100) + std::round(ask * 100)) / 2 : std::round(mid * 100);
        for (const auto *ptr : active) {
            const auto &o = *ptr;
            const int side = o.side;
            const double q = o.remaining;
            const double age = (clock - trading_clock(o.birth)) / second;
            const auto &total = groups.total[side];
            out[total[0]] += 1;
            out[total[1]] += q;
            out[total[2]] += o.price * q;
            out[groups.ages[side][0]] += age;
            out[groups.ages[side][1]] += age * q;
            for (int k = 0; k < 3; ++k) {
                if (age <= std::array<int, 3>{5, 60, 600}[k]) {
                    const auto &idx = groups.young[side][k];
                    out[idx[0]] += 1;
                    out[idx[1]] += q;
                    out[idx[2]] += o.price * q;
                }
                const double distance = std::array<double, 3>{0.002, 0.005, 0.01}[k];
                const double price_cent = std::round(o.price * 100);
                if (depth_mid > 0 && (side == 1 ? price_cent <= depth_mid_cent * (1 + distance) : price_cent >= depth_mid_cent * (1 - distance))) {
                    const auto &idx = groups.depth[side][k];
                    out[idx[0]] += 1;
                    out[idx[1]] += q;
                    out[idx[2]] += age;
                    out[idx[3]] += age * q;
                }
            }
        }
        for (int side = 0; side < 2; ++side) {
            std::vector<std::array<double, 2>> levels;
            for (const auto &[price, value] : price_levels[side]) levels.push_back(value);
            if (side == 0) std::reverse(levels.begin(), levels.end());
            for (int k = 0; k < 3; ++k) {
                for (size_t j = 0; j < levels.size() && j < size_t(std::array<int, 3>{2, 5, 10}[k]); ++j) {
                    out[groups.levels[side][k][0]] += levels[j][0];
                    out[groups.levels[side][k][1]] += levels[j][1];
                }
            }
        }
        open = high = low = close;
        high_tau = low_tau = 0;
        has_trade = false;
        return out;
    }
};

} // namespace feature::mbo
