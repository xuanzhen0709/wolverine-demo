#pragma once

#include "columns.hpp"
#include "flow_groups.hpp"
#include "order_book.hpp"
#include "schedule.hpp"

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <limits>
#include <map>
#include <tuple>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include <wolverine/event.hpp>
#include <wolverine/event_traits.hpp>

// One engine per stock: a single order table and price book, one time-ordered
// pass over every frame, and the six feature families as hooks on the shared
// order/cancel/trade events.
namespace feature::mbo {

using namespace cfi::wolverine;
using Values = std::array<double, feature_count>;

// ---------------------------------------------------------------- helpers ----

namespace algo {
inline constexpr int64_t tolerance = 50000000LL; // 50 ms

inline std::array<bool, cancel_groups> cancel_matches(int64_t lifetime) {
    // Positive multiples only: 0 seconds is not an algo cancellation lifetime.
    const int64_t multiple = (lifetime + 3 * second / 2) / (3 * second);
    const bool triples = multiple >= 1 && std::abs(lifetime - multiple * 3 * second) <= tolerance;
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

// Message time selects groups only; the output row follows the frame.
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

// Zero-price cancellations are valued at the message mid when both sides quote.
inline double cancellation_price(double price, double bid, double ask, int64_t bid_qty, int64_t ask_qty) {
    if (price != 0) return price;
    if (std::isfinite(bid) && std::isfinite(ask) && bid > 0 && ask > bid && bid_qty > 0 && ask_qty > 0) {
        return (bid + ask) * 0.5;
    }
    return nan;
}

// Per-row set of aggressor ids already counted in one trade group.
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
} // namespace algo

namespace auction {
struct Amounts {
    std::array<double, 3> values{}; // vol, amt, cnt

    void add(double price, int64_t qty, bool count = true) {
        values[0] += qty;
        values[1] += price * qty;
        values[2] += count;
    }
};
using Sides = std::array<Amounts, 2>;
} // namespace auction

namespace aggr {
inline constexpr int64_t minimum_gap = 10000000LL; // 10 ms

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

struct Aggressor {
    uint64_t id;
    int64_t first_time;
    int64_t volume;
    int side;
};
} // namespace aggr

namespace idt {
inline constexpr int64_t replace_window = 50000000LL; // 50 ms

// Human quantity set: {1, 2, 3, 5} * 10^k * 100 shares, k >= 0.
inline bool round_quantity(int64_t qty) {
    if (qty <= 0 || qty % 100 != 0) return false;
    qty /= 100;
    while (qty % 10 == 0) qty /= 10;
    return qty == 1 || qty == 2 || qty == 3 || qty == 5;
}

inline int pair_group(uint8_t cell) {
    switch (cell) {
    case FitCmp: case PegCmp: case AwayCmp: return 0;
    case FitRnd: case PegRnd: case AwayRnd: return 1;
    case Sweep: return 2;
    default: return -1;
    }
}

// Price is the native nonzero price or the estimated whole-order amount / qty.
// Quotes and size come from the original order message.
inline uint8_t classify(double price, int64_t qty, bool buy, double bp, int64_t bv, double ap, int64_t av) {
    if (!valid_price(price)) return cell_count;
    const double own = buy ? bp : ap;
    const double opposite = buy ? ap : bp;
    const int64_t opposite_qty = buy ? av : bv;
    const bool marketable = valid_price(opposite) && (buy ? price >= opposite : price <= opposite);
    const bool round = round_quantity(qty);
    if (marketable) return qty <= opposite_qty ? (round ? FitRnd : FitCmp) : Sweep;
    const bool pegged = !valid_price(own) || (buy ? price >= own : price <= own);
    return pegged ? (round ? PegRnd : PegCmp) : (round ? AwayRnd : AwayCmp);
}

// Executions of one zero-price order inside the current frame.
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

// Whole-order amount of a zero-price order: frame executions plus the remainder
// at the last execution price; without executions, the own-side quote history.
inline double order_amount(int64_t quantity, double own_quote, const FrameFills &fills) {
    if (fills.quantity == 0) return own_quote * quantity;
    return fills.amount + (quantity - fills.quantity) * fills.last_price;
}

struct Cancelled {
    int64_t time;
    int64_t qty;
    bool buy;
    bool used;
};

struct Registered {
    uint64_t id;
    int64_t time;
    int64_t qty;
    bool buy;
};

struct PendingLeg {
    uint64_t id;
    int side;
    double price;
    int64_t qty;
    bool first;
};
} // namespace idt

struct LastTrade {
    int64_t time = -1;
    int side = 0;
};

// Field pointers of one cs-mbo frame.
struct Frame {
    using O = CsMboEvent::OrderFldType;
    using C = CsMboEvent::CancelFldType;
    using T = CsMboEvent::TradeFldType;
    const uint32_t *oc = nullptr;
    const int64_t *const *ot = nullptr;
    const uint64_t *const *ol = nullptr;
    const double *const *op = nullptr;
    const int64_t *const *oq = nullptr;
    const Side *const *os = nullptr;
    const uint64_t *const *oi = nullptr;
    const double *const *obp = nullptr;
    const int64_t *const *obv = nullptr;
    const double *const *oap = nullptr;
    const int64_t *const *oav = nullptr;
    const uint32_t *cc = nullptr;
    const int64_t *const *ct = nullptr;
    const uint64_t *const *cl = nullptr;
    const double *const *cp = nullptr;
    const int64_t *const *cq = nullptr;
    const Side *const *cs = nullptr;
    const uint64_t *const *ci = nullptr;
    const double *const *cbp = nullptr;
    const int64_t *const *cbv = nullptr;
    const double *const *cap = nullptr;
    const int64_t *const *cav = nullptr;
    const uint32_t *tc = nullptr;
    const int64_t *const *tt = nullptr;
    const uint64_t *const *tl = nullptr;
    const double *const *tp = nullptr;
    const int64_t *const *tq = nullptr;
    const Side *const *ts = nullptr;
    const uint64_t *const *tb = nullptr;
    const uint64_t *const *ta = nullptr;
    const uint8_t *const *tph = nullptr;

    explicit Frame(const CsMboEvent *ev) {
        oc = CsMboUtils::get_fld<O::Cnt>(ev);
        ot = CsMboUtils::get_fld<O::Exchtime>(ev);
        ol = CsMboUtils::get_fld<O::Localtime>(ev);
        op = CsMboUtils::get_fld<O::Price>(ev);
        oq = CsMboUtils::get_fld<O::Qty>(ev);
        os = CsMboUtils::get_fld<O::Side>(ev);
        oi = CsMboUtils::get_fld<O::OrderId>(ev);
        obp = CsMboUtils::get_fld<O::BidPrice>(ev);
        obv = CsMboUtils::get_fld<O::BidSize>(ev);
        oap = CsMboUtils::get_fld<O::AskPrice>(ev);
        oav = CsMboUtils::get_fld<O::AskSize>(ev);
        cc = CsMboUtils::get_fld<C::Cnt>(ev);
        ct = CsMboUtils::get_fld<C::Exchtime>(ev);
        cl = CsMboUtils::get_fld<C::Localtime>(ev);
        cp = CsMboUtils::get_fld<C::Price>(ev);
        cq = CsMboUtils::get_fld<C::Qty>(ev);
        cs = CsMboUtils::get_fld<C::Side>(ev);
        ci = CsMboUtils::get_fld<C::OrderId>(ev);
        cbp = CsMboUtils::get_fld<C::BidPrice>(ev);
        cbv = CsMboUtils::get_fld<C::BidSize>(ev);
        cap = CsMboUtils::get_fld<C::AskPrice>(ev);
        cav = CsMboUtils::get_fld<C::AskSize>(ev);
        tc = CsMboUtils::get_fld<T::Cnt>(ev);
        tt = CsMboUtils::get_fld<T::Exchtime>(ev);
        tl = CsMboUtils::get_fld<T::Localtime>(ev);
        tp = CsMboUtils::get_fld<T::Price>(ev);
        tq = CsMboUtils::get_fld<T::Qty>(ev);
        ts = CsMboUtils::get_fld<T::Side>(ev);
        tb = CsMboUtils::get_fld<T::BidId>(ev);
        ta = CsMboUtils::get_fld<T::AskId>(ev);
        tph = CsMboUtils::get_fld<T::TradingPhase>(ev);
    }
};

// ------------------------------------------------------------- instrument ----

class Instrument {
public:
    // Reconstruction diagnostics, summed at EOD.
    uint64_t missing_cancels = 0;
    uint64_t missing_legs = 0;
    uint64_t duplicate_orders = 0;
    uint64_t negative_remaining = 0;
    uint64_t held_orders = 0;
    uint64_t late_booked = 0;
    uint64_t pending_self_cancel_ioc = 0;  // pending order cancelled no later than its last activity
    uint64_t pending_self_cancel_late = 0; // pending order cancelled after its last activity
    uint64_t late_trades = 0;              // continuous trades earlier than the reference trade
    double crossed_seconds = 0;

    // Values of the row completed by the latest frame.
    Values out{};

    void start(bool shanghai, double up, double down) {
        shanghai_ = shanghai;
        limit_[0] = valid_price(up) ? cents(up) : -1;
        limit_[1] = valid_price(down) ? cents(down) : -1;
        clock_ = trading_clock(am_open);
        cover_start_ = cover_end_ = clock_;
        limitup_ = up;
        limitdown_ = down;
        preclose_ = std::trunc((up + down) * 50) / 100;
        close_ = open_ = high_ = low_ = preclose_;
    }

    // Processes one frame of one stock in exchange order. Returns true when the
    // frame completed an output row, whose values are then in `out`.
    bool process_frame(const Frame &f, size_t ins, int64_t frame, std::vector<uint64_t> &cancel_seq) {
        const bool first = frame == am_open;
        const int completed = completed_row(frame);
        row_ = frame_row(frame);
        split_done_ = false;
        previous_frame_close_ = close_;
        const uint32_t no = f.oc[ins];
        const uint32_t nc = f.cc[ins];
        const uint32_t nt = f.tc[ins];
        begin_frame(f, ins, first, no, nt);
        set_frame_cancels(f.ci[ins], f.ct[ins], nc);
        cancel_seq.resize(nc);
        for (uint32_t j = 0, p = 0; j < nc; ++j) {
            while (p < no && std::pair{f.ot[ins][p], f.ol[ins][p]} <= std::pair{f.ct[ins][j], f.cl[ins][j]}) ++p;
            cancel_seq[j] = p > 0 && f.ot[ins][p - 1] == f.ct[ins][j] ? f.oi[ins][p - 1] : 0;
        }
        // Orders and trades share the exchange sequence: a trade is keyed by the larger
        // of its two order ids, so ties of the same exchtime put both legs before their
        // execution. A cancel is keyed by the last order of the same 10 ms tick received
        // (localtime) before it, so it follows that order and precedes later orders.
        using Key = std::tuple<int64_t, uint64_t, int>;
        constexpr Key done{std::numeric_limits<int64_t>::max(), 0, 0};
        const auto order_key = [&](uint32_t j) { return j < no ? Key{f.ot[ins][j], f.oi[ins][j], 0} : done; };
        const auto cancel_key = [&](uint32_t j) { return j < nc ? Key{f.ct[ins][j], cancel_seq[j], 2} : done; };
        const auto trade_key = [&](uint32_t j) {
            return j < nt ? Key{f.tt[ins][j], std::max(f.tb[ins][j], f.ta[ins][j]), 1} : done;
        };
        uint32_t i = 0, j = 0, k = 0;
        while (i < no || j < nc || k < nt) {
            const Key ko = order_key(i), kc = cancel_key(j), kt = trade_key(k);
            const int64_t t = std::get<0>(ko <= kc && ko <= kt ? ko : kt <= kc ? kt : kc);
            // The opening frame holds the call auction and the first continuous seconds:
            // row 0 closes before the first message at or after 09:30.
            if (first && !split_done_ && t >= am_open) split();
            if (ko <= kc && ko <= kt) {
                order(f.oi[ins][i], f.os[ins][i] == Side::BID ? 0 : 1, f.ot[ins][i], f.op[ins][i], f.oq[ins][i],
                    Quote(f.obp[ins][i], f.obv[ins][i], f.oap[ins][i], f.oav[ins][i]));
                ++i;
            } else if (kt <= kc) {
                trade(f.tb[ins][k], f.ta[ins][k], f.ts[ins][k] == Side::BID ? 0 : 1, f.tt[ins][k], f.tp[ins][k],
                    f.tq[ins][k], f.tt[ins][k] < am_open || f.tph[ins][k] != 2);
                ++k;
            } else {
                cancel(f.ci[ins][j], f.cs[ins][j] == Side::BID ? 0 : 1, f.ct[ins][j], f.cp[ins][j], f.cq[ins][j],
                    Quote(f.cbp[ins][j], f.cbv[ins][j], f.cap[ins][j], f.cav[ins][j]));
                ++j;
            }
        }
        if (first && !split_done_) split();
        end_frame(frame);
        if (first) return true;
        if (completed < 0) return false;
        finish_row(completed, frame);
        return true;
    }

private:
    // ------------------------------------------------------------ frame ----

    void begin_frame(const Frame &f, size_t ins, bool first, uint32_t no, uint32_t nt) {
        // idt: executions of this frame's zero-price orders, for their valuation.
        fills_.clear();
        for (uint32_t j = 0; j < no; ++j) {
            if ((!first || f.ot[ins][j] >= am_open) && f.op[ins][j] == 0) fills_.try_emplace(f.oi[ins][j]);
        }
        if (fills_.empty()) return;
        for (uint32_t j = 0; j < nt; ++j) {
            if (first && f.tt[ins][j] < am_open) continue;
            for (uint64_t id : {f.tb[ins][j], f.ta[ins][j]}) {
                const auto at = fills_.find(id);
                if (at != fills_.end()) at->second.add(f.tp[ins][j], f.tq[ins][j], f.tt[ins][j], f.tl[ins][j]);
            }
        }
    }

    // Frame-local list of cancel (id, time), used to recognise immediate-or-cancel remainders.
    void set_frame_cancels(const uint64_t *ids, const int64_t *times, uint32_t count) {
        frame_cancels_.clear();
        for (uint32_t j = 0; j < count; ++j) frame_cancels_.emplace_back(ids[j], times[j]);
        std::sort(frame_cancels_.begin(), frame_cancels_.end());
    }

    void split() {
        split_done_ = true;
        end_frame(am_open);
        finish_row(0, am_open);
        row_ = 1;
    }

    // After every message of one frame: rest the pending remainder, settle marketable
    // orders, resolve cancel-replace pairs and their executions, drop finished orders.
    void end_frame(int64_t frame) {
        if (pending_) flush();
        for (uint64_t id : marketable_) {
            const auto &o = orders_.find(id)->second;
            add_micro(micro::MkFSize, o.side, double(o.aggressive));
            if (o.slot >= 0) add_micro(micro::MkResid, o.side, double(o.remaining));
        }
        marketable_.clear();
        for (const auto &r : registered_) {
            if (!replaces(r.time, r.qty, r.buy)) continue;
            const auto at = orders_.find(r.id);
            if (at != orders_.end()) at->second.replace = true;
        }
        registered_.clear();
        for (const auto &leg : pending_legs_) {
            const auto at = orders_.find(leg.id);
            if (at != orders_.end() && at->second.replace) add_idt(idt::Replace, leg.side, leg.price, leg.qty, leg.first);
        }
        pending_legs_.clear();
        expire(frame);
        for (uint64_t id : dead_) {
            const auto at = orders_.find(id);
            if (at == orders_.end() || at->second.remaining > 0) continue;
            if (at->second.remaining < 0) ++negative_remaining;
            orders_.erase(at);
        }
        dead_.clear();
    }

    // ------------------------------------------------------------ events ----

    double tau(int64_t t) const { return std::clamp(double(t - origin_) / minute, 0.0, 1.0); }

    void order(uint64_t id, int side, int64_t t, double native, int64_t qty, const Quote &quote) {
        // idt: all raw orders advance the quote history, restated ones included.
        if (valid_price(quote.bid_price)) last_quote_[0] = quote.bid_price;
        if (valid_price(quote.ask_price)) last_quote_[1] = quote.ask_price;
        // SH may restate original ids at 15:00; the original records stand.
        const bool restated = shanghai_ && t >= market_close && id <= max_order_id_;
        max_order_id_ = std::max(max_order_id_, id);
        if (restated) return;
        if (pending_) flush();
        integrate(t);
        auto [at, inserted] = orders_.try_emplace(id);
        if (!inserted) ++duplicate_orders;
        auto &o = at->second;
        o = Order{};
        o.birth = t;
        o.original = qty;
        o.remaining = qty;
        o.side = static_cast<int8_t>(side);
        o.zero = native == 0;
        o.price = o.zero ? 0 : cents(native);
        o.quote = quote.own(side);
        o.native = native;
        o.legacy = t < am_open;
        o.opening = t < auction_end;
        flow_order(o, side, t, native, qty, quote);
        micro_order(id, o, side, t, qty, quote);
        idt_order(id, o, side, t, native, qty, quote);
    }

    void cancel(uint64_t id, int side, int64_t t, double native, int64_t qty, const Quote &quote) {
        if (pending_ && pending_id_ == id) {
            const auto self = orders_.find(id);
            if (self != orders_.end()) {
                if (t <= std::max(self->second.birth, self->second.last_fill)) {
                    ++pending_self_cancel_ioc;
                } else {
                    ++pending_self_cancel_late;
                }
            }
        }
        if (pending_) flush();
        integrate(t);
        const bool eligible = continuous(t);
        const double q = qty;
        if (eligible) {
            if (const auto *last = reference(t)) {
                const bool hit = side == (last->side == 0 ? 1 : 0);
                add_micro(hit ? micro::CRhCt : micro::CRaCt, side, 1);
                add_micro(hit ? micro::CRhSize : micro::CRaSize, side, q);
            }
        }
        // flow: a missing same-side quote is valued at the last completed frame's trade price.
        const double own_price = side == 0 ? quote.bid_price : quote.ask_price;
        const double flow_price = native != 0 ? native : std::isnan(own_price) ? previous_frame_close_ : own_price;
        flow_flow(side, 1, flow_price, qty, tau(t), t, quote.bid_price, quote.ask_price);
        const auto at = orders_.find(id);
        if (at == orders_.end()) {
            ++missing_cancels;
            if (eligible) add_micro(micro::CMissCt, side, 1);
            return;
        }
        auto &o = at->second;
        algo_cancel(o, side, t, native, qty, quote);
        auction_cancel(o, t, qty);
        idt_cancel(o, side, t, qty, eligible);
        flow_cancel(o, side, t, flow_price, qty);
        micro_cancel(o, side, t, qty, quote, eligible);
        o.remaining -= qty;
        o.cancelled = true;
        unbook(o, t, false, eligible);
        if (o.remaining <= 0) dead_.push_back(id);
    }

    void trade(uint64_t bid_id, uint64_t ask_id, int side, int64_t t, double price, int64_t qty, bool auction) {
        const double tau_t = tau(t);
        flow_trade_stats(price, qty, tau_t);
        if (side == 0 || auction) flow_trade_flow(0, bid_id, price, qty, tau_t);
        if (side == 1 || auction) flow_trade_flow(1, ask_id, price, qty, tau_t);
        if (auction) {
            for (uint64_t id : {bid_id, ask_id}) {
                const auto at = orders_.find(id);
                if (at == orders_.end()) { ++missing_legs; continue; }
                auto &o = at->second;
                auction_trade(o, t, qty, side, id == bid_id ? 0 : 1);
                fill(o, t, price, qty);
                unbook(o, t, true, false);
                if (o.remaining <= 0) dead_.push_back(id);
            }
            return;
        }
        const uint64_t aggressor = side == 0 ? bid_id : ask_id;
        const uint64_t passive = side == 0 ? ask_id : bid_id;
        if (pending_ && pending_id_ != aggressor) flush();
        integrate(t);
        const bool eligible = continuous(t);
        const int64_t p = cents(price);
        const double q = qty;
        flow_trade_continuous(side, aggressor, passive, t, price, qty);
        algo_trade(side, aggressor, t, price, qty);
        aggr_trade(side, aggressor, t, qty);
        idt_trade(bid_id, ask_id, t, price, qty, eligible);
        const auto resting = orders_.find(passive);
        if (resting != orders_.end()) {
            auto &o = resting->second;
            const int s = o.side;
            // A held order that entered the book unseen (price cage moved) rests from its first passive fill.
            if (o.slot < 0 && o.remaining > 0 && !o.cancelled && o.price > 0) {
                ++late_booked;
                book(passive, o, o.price, t);
            }
            const double age = elapsed(o.birth, t);
            if (eligible && !o.legacy) {
                add_micro(micro::PLegCt, s, 1);
                add_micro(micro::PAgeCt, s, age);
                add_micro(micro::PAgeSize, s, age * q);
                if (age > 600) {
                    add_micro(micro::PLongCt, s, 1);
                    add_micro(micro::PLongSize, s, q);
                }
                if (o.first_fill < 0 && !o.zero) {
                    add_micro(micro::PTtfCt, s, 1);
                    add_micro(micro::PTtf, s, age);
                }
            }
            if (o.first_fill < 0) o.first_fill = t;
            auction_trade(o, t, qty, side, 1 - side);
            fill(o, t, price, qty);
            unbook(o, t, true, eligible);
            if (o.remaining == 0 && eligible && !o.legacy) {
                add_micro(micro::PfCt, s, 1);
                add_micro(micro::PfSize, s, double(o.original));
                add_micro(micro::PfAgeCt, s, age);
            }
            if (o.remaining <= 0) dead_.push_back(passive);
        } else {
            ++missing_legs;
        }
        const auto taker = orders_.find(aggressor);
        if (taker != orders_.end()) {
            auto &o = taker->second;
            if (eligible && !o.zero) {
                const int64_t slack = side == 0 ? o.price - p : p - o.price;
                add_micro(micro::TSlack, side, q * double(std::max<int64_t>(slack, 0)) / 100);
                if (slack != 0) add_micro(micro::TSlackSize, side, q);
            }
            fill(o, t, price, qty);
            o.aggressive += qty;
            unbook(o, t, true, eligible);
            if (o.remaining <= 0) {
                dead_.push_back(aggressor);
            } else if (o.slot < 0 && !pending_) {
                // A held (price-cage) order released into matching rests after its executions.
                pending_ = true;
                pending_id_ = aggressor;
            }
        } else {
            ++missing_legs;
        }
        if (eligible) {
            remember(t, side);
            cover(t);
        }
    }

    // Shared execution bookkeeping of one leg.
    void fill(Order &o, int64_t t, double price, int64_t qty) {
        o.remaining -= qty;
        o.filled += qty;
        o.last_fill = t;
        o.last_price = cents(price);
        if (o.zero) o.value = price;
    }

    // -------------------------------------------------------------- algo ----

    void algo_cancel(const Order &o, int side, int64_t t, double native, int64_t qty, const Quote &quote) {
        if (row_ < 0) return;
        const int64_t lifetime = t - o.birth;
        const auto matches = algo::cancel_matches(lifetime);
        const double price = algo::cancellation_price(native, quote.bid_price, quote.ask_price, quote.bid_size, quote.ask_size);
        for (int group = 0; group < algo::cancel_groups; ++group) {
            if (matches[group]) add_algo(group, side, price, qty, true);
        }
    }

    void algo_trade(int side, uint64_t aggressor, int64_t t, double price, int64_t qty) {
        if (row_ < 0) return;
        const auto matches = algo::trade_matches(t);
        for (int group = 0; group < algo::trade_groups; ++group) {
            if (!matches[group]) continue;
            const bool first = trade_counts_[group].insert(row_, side, aggressor);
            add_algo(group + algo::cancel_groups, side, price, qty, first);
        }
    }

    void add_algo(int group, int side, double price, int64_t qty, bool first) {
        auto *bar = algo_bar_.data() + algo::index(group, side, 0);
        bar[0] += qty;
        bar[1] += price * qty;
        bar[2] += first;
    }

    // ----------------------------------------------------------- auction ----

    void auction_cancel(Order &o, int64_t t, int64_t qty) {
        if (row_ < 0 || !o.opening || t < am_open) return;
        auction_cancels_[o.side].add(o.native, qty, o.cancel_row != row_);
        o.cancel_row = row_;
    }

    // Only the passive leg of a post-open execution is an auction-cohort flow.
    void auction_trade(Order &o, int64_t t, int64_t qty, int aggressor_side, int leg_side) {
        if (row_ < 0 || !o.opening || t < am_open || leg_side == aggressor_side) return;
        auction_trades_[leg_side].add(o.native, qty, o.trade_row != row_);
        o.trade_row = row_;
    }

    // -------------------------------------------------------------- aggr ----

    void aggr_trade(int side, uint64_t id, int64_t t, int64_t qty) {
        if (row_ < 0) return;
        const auto [position, inserted] = aggr_pending_[side].try_emplace(id, aggr::Aggressor{id, t, qty, side});
        if (!inserted) {
            auto &order = position->second;
            order.first_time = std::min(order.first_time, t);
            order.volume += qty;
        }
    }

    void aggr_finish() {
        aggr_ordered_.clear();
        for (const auto &side : aggr_pending_) {
            for (const auto &[id, order] : side) aggr_ordered_.push_back(&order);
        }
        // Original order ids preserve submission order within a stock/day; restore it
        // rather than sorting by execution arrival or by volume.
        std::sort(aggr_ordered_.begin(), aggr_ordered_.end(), [](const auto *a, const auto *b) {
            return std::tie(a->id, a->side) < std::tie(b->id, b->side);
        });
        for (const auto *order : aggr_ordered_) {
            // One shared predecessor for both directions.
            aggr_bar_[order->side].add(order->volume, order->first_time - aggr_previous_);
            aggr_previous_ = order->first_time;
        }
        aggr_ordered_.clear();
        for (auto &side : aggr_pending_) side.clear();
    }

    // --------------------------------------------------------------- idt ----

    void idt_order(uint64_t id, Order &o, int side, int64_t t, double native, int64_t qty, const Quote &quote) {
        if (row_ < 0 || !continuous(t)) return;
        double price = native;
        if (price == 0) {
            const auto fills = fills_.find(id);
            price = idt::order_amount(qty, last_quote_[side], fills == fills_.end() ? idt::FrameFills{} : fills->second) / qty;
        }
        o.cell = idt::classify(price, qty, side == 0, quote.bid_price, quote.bid_size, quote.ask_price, quote.ask_size);
        o.tracked = true;
        if (o.cell < idt::cell_count) idt_bar_[idt::sub_vol(o.cell, side)] += qty;
        if (valid_price(native) && (o.cell == idt::AwayCmp || o.cell == idt::AwayRnd)) {
            const int digit = std::llround(native * 100) % 10;
            if (digit == 8 || digit == 4) idt_bar_[idt::digit(digit == 8 ? 0 : 1, side)] += 1;
        }
        registered_.push_back({id, t, qty, side == 0});
    }

    void idt_cancel(const Order &o, int side, int64_t t, int64_t qty, bool eligible) {
        if (row_ < 0 || !eligible || !o.tracked) return;
        if (o.cell < idt::cell_count) idt_bar_[idt::cxl_vol(o.cell, side)] += qty;
        // A strategic cancel is later than its order's submission tick; same-tick cancels
        // are exchange removals of unfilled market-type remainders.
        if (t > o.birth) cancels_.push_back({t, qty, side == 0, false});
    }

    void idt_trade(uint64_t bid_id, uint64_t ask_id, int64_t t, double price, int64_t qty, bool eligible) {
        if (row_ < 0 || !eligible) return;
        const auto bid = orders_.find(bid_id);
        const auto ask = orders_.find(ask_id);
        if (bid != orders_.end() && ask != orders_.end() && bid->second.tracked && ask->second.tracked) {
            const int buy_group = idt::pair_group(bid->second.cell);
            const int sell_group = idt::pair_group(ask->second.cell);
            if (buy_group >= 0 && sell_group >= 0) idt_bar_[idt::pair(buy_group, sell_group)] += qty;
        }
        for (const auto &[id, side] : {std::pair{bid_id, 0}, std::pair{ask_id, 1}}) {
            const auto position = orders_.find(id);
            if (position == orders_.end() || !position->second.tracked) continue;
            const auto &o = position->second;
            const bool first = counted_[side].insert(id).second;
            if (o.cell < idt::cell_count) add_idt(o.cell, side, price, qty, first);
            // The replace flag is settled at frame end, after this frame's cancels.
            pending_legs_.push_back({id, side, price, qty, first});
        }
    }

    void add_idt(int group, int side, double price, int64_t qty, bool first) {
        idt_bar_[idt::vol(group, side)] += qty;
        idt_bar_[idt::cnt(group, side)] += first;
        idt_bar_[idt::amt(group, side)] += price * qty;
    }

    // Fast cancel-replace: the latest unused strategic cancel on the same side with the
    // same quantity, at most 50 ms before the new order (same 10 ms tick allowed).
    bool replaces(int64_t t, int64_t qty, bool buy) {
        for (auto it = cancels_.rbegin(); it != cancels_.rend(); ++it) {
            if (it->time > t) continue;
            if (t - it->time > idt::replace_window) break;
            if (!it->used && it->buy == buy && it->qty == qty) {
                it->used = true;
                return true;
            }
        }
        return false;
    }

    void expire(int64_t now) {
        const auto keep = std::find_if(cancels_.begin(), cancels_.end(), [&](const idt::Cancelled &c) {
            return now - c.time <= 4 * second;
        });
        cancels_.erase(cancels_.begin(), keep);
    }

    // ------------------------------------------------------------- micro ----

    void add_micro(int measure, int side, double value) { micro_bar_[micro::index(measure, side)] += value; }

    void micro_order(uint64_t id, Order &o, int side, int64_t t, int64_t qty, const Quote &quote) {
        // Call-auction orders all rest; matching happens through the auction trades.
        if (o.legacy) {
            if (!o.zero) book(id, o, o.price, t);
            return;
        }
        const int64_t opposite = quote.opposite(side);
        const bool marketable = !o.zero && opposite > 0 && (side == 0 ? o.price >= opposite : o.price <= opposite);
        if (o.zero || marketable) {
            pending_ = true;
            pending_id_ = id;
        } else {
            book(id, o, o.price, t);
        }
        if (!continuous(t)) return;
        const double q = qty;
        if (marketable) {
            add_micro(micro::MkCt, side, 1);
            add_micro(micro::MkSize, side, q);
            marketable_.push_back(id);
        }
        if (!o.zero && !marketable && quote.bid > 0 && quote.ask > 0 && quote.own(side) != limit_[side]) {
            // Ticks behind the own best; negative means strictly inside the spread.
            const int64_t behind = side == 0 ? quote.bid - o.price : o.price - quote.ask;
            if (behind == 0) {
                const double ahead = quote.own_size(side);
                if (ahead > 0) {
                    add_micro(micro::OJnCt, side, 1);
                    add_micro(micro::OJnSize, side, q);
                    add_micro(micro::OJnQa, side, ahead);
                    add_micro(micro::OJnQr, side, ahead / (ahead + q));
                }
            } else if (behind > 0) {
                add_micro(behind <= 4 ? micro::OBk1Ct : micro::OBk5Ct, side, 1);
                add_micro(behind <= 4 ? micro::OBk1Size : micro::OBk5Size, side, q);
                add_micro(micro::OBkTicks, side, double(std::min<int64_t>(behind, 50)));
            } else {
                add_micro(micro::LvNCt, side, 1);
            }
        }
        if (const auto *last = reference(t)) {
            const int hit = last->side == 0 ? 1 : 0;
            if (!o.zero && !marketable) {
                if (side == hit) {
                    add_micro(micro::ORhCt, side, 1);
                    add_micro(micro::ORhSize, side, q);
                    add_micro(micro::ORhLat, side, elapsed(last->time, t));
                } else {
                    add_micro(micro::ORaCt, side, 1);
                    add_micro(micro::ORaSize, side, q);
                }
            }
            if (marketable && side == last->side) {
                add_micro(micro::MkRsCt, side, 1);
                add_micro(micro::MkRsSize, side, q);
            }
        }
    }

    void micro_cancel(const Order &o, int side, int64_t t, int64_t qty, const Quote &quote, bool eligible) {
        if (!eligible) return;
        const double q = qty;
        const double age = elapsed(o.birth, t);
        if (!o.legacy) {
            add_micro(micro::CAgeCt, side, age);
            add_micro(micro::CAgeSize, side, age * q);
            if (age > 600) {
                add_micro(micro::CLongCt, side, 1);
                add_micro(micro::CLongSize, side, q);
            }
        }
        if (o.filled > 0 && t > o.last_fill && same_half(o.last_fill, t) &&
            trading_clock(t) - trading_clock(o.last_fill) <= second) {
            add_micro(micro::CTchCt, side, 1);
            add_micro(micro::CTchSize, side, q);
        }
        if (o.filled == 0) {
            add_micro(micro::CNfrCt, side, 1);
            add_micro(micro::CNfrSize, side, q);
        }
        const int64_t own = quote.own(side);
        if (!o.legacy && !o.zero && quote.bid > 0 && quote.ask > 0 && o.price == own && own != limit_[side]) {
            add_micro(micro::CBstCt, side, 1);
            add_micro(micro::CBstSize, side, q);
            if (quote.own_size(side) > 0) add_micro(micro::CBstFr, side, q / quote.own_size(side));
            if (o.slot >= 0 && o.level == own && !levels_[side].empty() && best(side) == own) {
                const auto &level = levels_[side].find(own)->second;
                const int64_t ahead = level.ahead(o.slot);
                add_micro(micro::CBstQr, side, double(ahead) / level.total);
                if (ahead == 0) {
                    add_micro(micro::CFrtCt, side, 1);
                    add_micro(micro::CFrtSize, side, q);
                }
            } else {
                add_micro(micro::CQMisCt, side, 1);
            }
        }
    }

    void micro_finish(int64_t frame, Values &values) {
        integrate(frame);
        const int64_t end = trading_clock(frame);
        const int64_t covered = std::min(cover_end_, end);
        if (covered > cover_start_) {
            micro_bar_[micro::TrWin] += double(covered - cover_start_) / second;
            cover_start_ = covered;
        }
        auto *o = values.data() + micro_offset;
        for (int f = 0; f < micro::feature_count; ++f) o[f] = micro_bar_[f];
        const double duration = tw_[0];
        o[micro::index(micro::V1Tw, 0)] = duration > 0 ? tw_[1] / duration : nan;
        o[micro::index(micro::V1Tw, 1)] = duration > 0 ? tw_[2] / duration : nan;
        o[micro::index(micro::C1Tw, 0)] = duration > 0 ? tw_[3] / duration : nan;
        o[micro::index(micro::C1Tw, 1)] = duration > 0 ? tw_[4] / duration : nan;
        o[micro::SprTw] = duration > 0 ? tw_[5] / duration : nan;
        for (int side = 0; side < 2; ++side) {
            if (levels_[side].empty()) {
                o[micro::index(micro::FrtAge, side)] = nan;
                o[micro::index(micro::FrtSize, side)] = nan;
                o[micro::index(micro::V1S, side)] = 0;
                o[micro::index(micro::C1S, side)] = 0;
                continue;
            }
            const auto &level = side == 0 ? levels_[0].rbegin()->second : levels_[1].begin()->second;
            size_t head = 0;
            while (level.qty[head] == 0) ++head;
            // A repeated order id overwrites the record of a resting order, leaving an
            // orphan book entry once the new copy is erased; its age is unknown.
            const auto front = orders_.find(level.ids[head]);
            o[micro::index(micro::FrtAge, side)] = front != orders_.end() ? elapsed(std::max(front->second.birth, am_open), frame) : nan;
            o[micro::index(micro::FrtSize, side)] = double(level.qty[head]);
            o[micro::index(micro::V1S, side)] = double(level.total);
            o[micro::index(micro::C1S, side)] = double(level.count);
        }
        micro_bar_.fill(0);
        tw_.fill(0);
    }

    int64_t best(int side) const {
        return side == 0 ? levels_[0].rbegin()->first : levels_[1].begin()->first;
    }

    void track_best(int side, int64_t t) {
        const int64_t price = levels_[side].empty() ? -1 : best(side);
        if (price != best_price_[side]) {
            best_price_[side] = price;
            best_since_[side] = t;
        }
    }

    void book(uint64_t id, Order &o, int64_t price, int64_t t) {
        o.level = price;
        o.slot = levels_[o.side][price].push(id, o.remaining);
        track_best(o.side, t);
    }

    // Moves a resting order's book quantity to max(remaining, 0). A best level emptied
    // by the change counts as a trade/cancel clearance outside limit prices.
    void unbook(Order &o, int64_t t, bool by_trade, bool eligible) {
        if (o.slot < 0) return;
        const int side = o.side;
        auto &levels = levels_[side];
        const auto at_level = levels.find(o.level);
        auto &level = at_level->second;
        level.change(o.slot, std::max<int64_t>(o.remaining, 0) - level.qty[o.slot]);
        if (level.qty[o.slot] > 0) return;
        o.slot = -1;
        if (--level.count == 0) {
            const bool was_best = o.level == best(side);
            if (was_best && eligible && o.level != limit_[side] && !levels_[1 - side].empty()) {
                add_micro(by_trade ? micro::LvTCt : micro::LvCCt, side, 1);
                add_micro(by_trade ? micro::LvTAge : micro::LvCAge, side, elapsed(std::max(best_since_[side], am_open), t));
            }
            levels.erase(at_level);
            track_best(side, t);
        } else if (level.ids.size() >= 64 && level.ids.size() > 4 * size_t(level.count)) {
            compact(level);
        }
    }

    void compact(Level &level) {
        size_t n = 0;
        for (size_t i = 0; i < level.ids.size(); ++i) {
            if (level.qty[i] == 0) continue;
            level.ids[n] = level.ids[i];
            level.qty[n] = level.qty[i];
            orders_.find(level.ids[n])->second.slot = static_cast<int32_t>(n);
            ++n;
        }
        level.ids.resize(n);
        level.qty.resize(n);
        level.rebuild();
    }

    bool immediate_cancel(uint64_t id, int64_t time) const {
        const auto at = std::lower_bound(frame_cancels_.begin(), frame_cancels_.end(), std::pair<uint64_t, int64_t>{id, 0});
        return at != frame_cancels_.end() && at->first == id && at->second <= time;
    }

    // A marketable or zero-price order rests once its own executions are over, unless the
    // exchange removes the remainder at the same instant (IOC/FOK types).
    void flush() {
        pending_ = false;
        auto &o = orders_.find(pending_id_)->second;
        const int64_t time = std::max(o.birth, o.last_fill);
        if (o.remaining <= 0 || o.cancelled || immediate_cancel(pending_id_, time)) return;
        // A marketable limit order that met no execution is outside the price cage and
        // waits invisibly; it enters the book only through later executions.
        if (!o.zero && o.aggressive == 0) {
            ++held_orders;
            return;
        }
        const int64_t price = !o.zero ? o.price : o.filled > 0 ? o.last_price : o.quote;
        if (price > 0) book(pending_id_, o, price, time);
    }

    void integrate(int64_t t) {
        const int64_t c = trading_clock(t);
        if (c <= clock_) return;
        if (!levels_[0].empty() && !levels_[1].empty()) {
            const int64_t bid = best(0);
            const int64_t ask = best(1);
            if (bid >= ask) crossed_seconds += double(c - clock_) / second;
            if (bid < ask && bid != limit_[0] && ask != limit_[1]) {
                const double dt = double(c - clock_) / second;
                const auto &b = levels_[0].rbegin()->second;
                const auto &a = levels_[1].begin()->second;
                tw_[0] += dt;
                tw_[1] += dt * b.total;
                tw_[2] += dt * a.total;
                tw_[3] += dt * b.count;
                tw_[4] += dt * a.count;
                tw_[5] += dt * (ask - bid);
            }
        }
        clock_ = c;
    }

    // A trade earlier than the reference trade (late message) changes nothing.
    void remember(int64_t t, int side) {
        if (t < last_trade_.time) {
            ++late_trades;
            return;
        }
        if (t > last_trade_.time) {
            previous_trade_ = last_trade_;
            last_trade_ = {t, side};
        } else {
            last_trade_.side = side;
        }
    }

    // Latest continuous trade strictly before t, within 1 s of trading clock in the same half.
    const LastTrade *reference(int64_t t) const {
        const LastTrade *last = last_trade_.time < t ? &last_trade_ : &previous_trade_;
        if (last->time < 0 || last->time >= t || !same_half(last->time, t)) return nullptr;
        return trading_clock(t) - trading_clock(last->time) <= second ? last : nullptr;
    }

    // Union of (trade, trade + 1 s] windows, capped at the end of the half session.
    void cover(int64_t t) {
        const int64_t c = trading_clock(t);
        const int64_t end = std::min(c + second, trading_clock(t <= am_close ? am_close : continuous_end));
        if (c > cover_end_) {
            micro_bar_[micro::TrWin] += double(cover_end_ - cover_start_) / second;
            cover_start_ = c;
            cover_end_ = end;
        } else {
            cover_end_ = std::max(cover_end_, end);
        }
    }

    // -------------------------------------------------------------- flow ----

    template <size_t N>
    void add_flow(const flow::Indices<N> &idx, const std::array<double, N> &weights) {
        for (size_t i = 0; i < N; ++i) if (idx[i] >= 0) cumulative_[idx[i]] += weights[i];
    }

    void flow_flow(int side, int stream, double price, int64_t quantity, double tau_t, int64_t time, double bid, double ask) {
        const double q = quantity;
        const double amount = price * q;
        const double logarithm = std::log(q);
        add_flow(flow::groups.flow[side][stream], std::array<double, 11>{1, q, amount, q * q, price * price * q,
            tau_t, tau_t * q, tau_t * tau_t, tau_t * tau_t * q, logarithm, q * logarithm});
        if (time - previous_event_[side][stream] <= 20000000) {
            add_flow(flow::groups.fast[side][stream], std::array<double, 4>{1, q, amount, q * q});
        }
        previous_event_[side][stream] = time;
        const double mid = (ask + bid) / 2;
        for (int k = 0; k < 3; ++k) {
            const double distance = std::array<double, 3>{0.002, 0.005, 0.01}[k];
            if (side == 1 ? price <= mid * (1 + distance) : price >= mid * (1 - distance)) {
                add_flow(flow::groups.range[side][stream][k], std::array<double, 3>{1, q, q * q});
            }
        }
    }

    void flow_quantity_pattern(int side, int stream, int64_t quantity, double amount) {
        const double q = quantity;
        const int code = (quantity / 100) % 1000;
        const std::array<bool, 5> include = {quantity == 100, quantity <= 1000,
            quantity > 0 && quantity % 1000 == 0, quantity > 0 && quantity % 5000 == 0,
            code > 0 && code % 111 == 0};
        for (int j = 0; j < (stream == 0 ? 5 : 2); ++j) {
            if (include[j]) add_flow(flow::groups.pattern[side][stream][j], std::array<double, 3>{1, q, amount});
        }
    }

    void flow_order(Order &o, int side, int64_t t, double native, int64_t quantity, const Quote &quote) {
        const double bid = quote.bid_price;
        const double ask = quote.ask_price;
        const double opposite = side == 0 ? ask : bid;
        const double own = side == 0 ? bid : ask;
        const double price = native != 0 ? native : std::isnan(opposite) ? own : opposite;
        flow_flow(side, 0, price, quantity, tau(t), t, bid, ask);
        const double q = quantity;
        const double amount = price * q;
        for (int k = 0; k < 3; ++k) {
            if (amount >= std::array<double, 3>{20000, 100000, 500000}[k]) {
                add_flow(flow::groups.large_order[side][k], std::array<double, 5>{1, q, amount, q * q, price * price * q});
            }
        }
        if (native == 0) add_flow(flow::groups.zero[side], std::array<double, 3>{1, q, q * q});
        flow_quantity_pattern(side, 0, quantity, amount);
        if (side == 0 ? price > bid : price < ask) {
            add_flow(flow::groups.improvement[side], std::array<double, 2>{1, q});
        }
        o.value = price;
    }

    void flow_cancel(const Order &o, int side, int64_t time, double price, int64_t quantity) {
        const double q = quantity;
        const double amount = price * q;
        add_flow(flow::groups.cancel_history[side][o.filled > 0], std::array<double, 3>{1, q, amount});
        add_flow(flow::groups.fill_history[side], std::array<double, 2>{double(o.filled), double(o.filled) / o.original});
        const int64_t age = trading_clock(time) - trading_clock(o.birth);
        for (int k = 0; k < 2; ++k) {
            if (age <= (k == 0 ? 5 : 60) * second) {
                add_flow(flow::groups.young_cancel[side][k], std::array<double, 3>{1, q, amount});
            }
            const int64_t period = (k == 0 ? 1 : 3) * second;
            const int64_t remainder = (time - o.birth) % period;
            if (std::min(remainder, period - remainder) <= 50000000) {
                add_flow(flow::groups.periodic[side][k], std::array<double, 3>{1, q, amount});
            }
        }
    }

    void flow_trade_stats(double price, int64_t quantity, double tau_t) {
        const double q = quantity;
        cumulative_[flow::f_tradenum] += 1;
        cumulative_[flow::f_vol] += q;
        cumulative_[flow::f_amt] += price * q;
        cumulative_[flow::f_sqamt] += price * price * q;
        cumulative_[flow::f_cubamt] += price * price * price * q;
        cumulative_[flow::f_pricesum] += price;
        cumulative_[flow::f_sqpricesum] += price * price;
        cumulative_[flow::f_tauct] += tau_t;
        cumulative_[flow::f_tausize] += tau_t * q;
        cumulative_[flow::f_tauamt] += tau_t * price * q;
        cumulative_[flow::f_taupricesum] += tau_t * price;
        cumulative_[flow::f_sqtauct] += tau_t * tau_t;
        cumulative_[flow::f_sqtausize] += tau_t * tau_t * q;
        if (!has_trade_) open_ = price;
        has_trade_ = true;
        close_ = price;
        if (price > high_) { high_ = price; high_tau_ = tau_t; }
        if (price < low_) { low_ = price; low_tau_ = tau_t; }
    }

    void flow_trade_flow(int side, uint64_t id, double price, int64_t quantity, double tau_t) {
        const bool inserted = trade_groups_[side].empty() || last_trade_id_[side] != id;
        if (inserted) trade_groups_[side].emplace_back();
        last_trade_id_[side] = id;
        auto &g = trade_groups_[side].back();
        const double q = quantity;
        g.quantity += q;
        g.amount += price * q;
        const auto &idx = flow::groups.flow[side][2];
        add_flow(idx, std::array<double, 11>{double(inserted), q, price * q, 0, price * price * q,
            inserted ? tau_t : 0, tau_t * q, inserted ? tau_t * tau_t : 0, tau_t * tau_t * q, 0, 0});
        fills_records_.push_back({trade_groups_[side].size() - 1, price, q, side});
    }

    void flow_trade_continuous(int side, uint64_t active_id, uint64_t passive_id, int64_t time, double price, int64_t quantity) {
        const double q = quantity;
        if (previous_side_ >= 0 && previous_side_ != side) cumulative_[flow::f_tflipct] += 1;
        previous_side_ = side;
        if (segment_.side != side || segment_.id != active_id) {
            finish_segment();
            // A run is emitted in the bucket containing the opposite event.
            if (run_.side >= 0 && run_.side != side) emit_run();
            segment_.side = side;
            segment_.id = active_id;
            segment_.time = time;
        }
        segment_.quantity += q;
        segment_.amount += price * q;
        segment_.prices.push_back(price);
        ++segment_.count;
        const auto at = orders_.find(passive_id);
        if (at != orders_.end()) {
            auto &o = at->second;
            if (!o.passive_seen && !o.cancelled) {
                const int64_t age = trading_clock(time) - trading_clock(o.birth);
                for (int k = 0; k < 2; ++k) {
                    if (age >= 0 && age <= (k == 0 ? 5 : 60) * second) {
                        add_flow(flow::groups.passive[1 - side][k], std::array<double, 3>{1, double(o.remaining), o.value * o.remaining});
                    }
                }
            }
            o.passive_seen = true;
        }
    }

    void emit_run() {
        if (run_.side < 0) return;
        const double n = run_.count;
        add_flow(flow::groups.merge[run_.side], std::array<double, 6>{1, run_.quantity, run_.amount,
            n * n, run_.quantity * run_.quantity, n});
        run_ = flow::Run{};
    }

    void finish_segment() {
        if (segment_.side < 0) return;
        const int side = segment_.side;
        const double q = segment_.quantity;
        const double amount = segment_.amount;
        std::sort(segment_.prices.begin(), segment_.prices.end());
        const double range = segment_.prices.back() - segment_.prices.front();
        const double levels = std::unique(segment_.prices.begin(), segment_.prices.end()) - segment_.prices.begin();
        const bool swept = levels >= 2;
        add_flow(flow::groups.sweep[side], std::array<double, 7>{double(swept), double(levels >= 3),
            swept ? q : 0, swept ? amount : 0, levels, levels * levels, range});
        const double n = segment_.count;
        add_flow(flow::groups.fill[side], std::array<double, 2>{n, n * n});
        if (segment_.time - previous_event_[side][2] <= 20000000) {
            add_flow(flow::groups.fast[side][2], std::array<double, 4>{1, q, amount, q * q});
        }
        previous_event_[side][2] = segment_.time;
        if (run_.side != side) emit_run();
        run_.side = side;
        run_.quantity += q;
        run_.amount += amount;
        ++run_.count;
        segment_ = flow::Segment{};
    }

    void finish_trade_groups() {
        for (int side = 0; side < 2; ++side) {
            const auto &idx = flow::groups.flow[side][2];
            for (const auto &g : trade_groups_[side]) {
                const double q = g.quantity;
                cumulative_[idx[3]] += q * q;
                cumulative_[idx[9]] += std::log(q);
                cumulative_[idx[10]] += q * std::log(q);
                flow_quantity_pattern(side, 1, static_cast<int64_t>(q), g.amount);
                for (int k = 0; k < 3; ++k) {
                    if (g.amount >= std::array<double, 3>{20000, 100000, 500000}[k]) {
                        cumulative_[flow::groups.large_trade[side][k][0]] += 1;
                    }
                }
            }
        }
        // Threshold selection is group based; summation preserves fill order.
        for (const auto &record : fills_records_) {
            const auto &g = trade_groups_[record.side][record.group];
            for (int k = 0; k < 3; ++k) {
                if (g.amount >= std::array<double, 3>{20000, 100000, 500000}[k]) {
                    const auto &idx = flow::groups.large_trade[record.side][k];
                    cumulative_[idx[1]] += record.quantity;
                    cumulative_[idx[2]] += record.price * record.quantity;
                }
            }
        }
        for (int side = 0; side < 2; ++side) trade_groups_[side].clear();
        fills_records_.clear();
    }

    void flow_finish(int64_t time, Values &values) {
        finish_segment();
        finish_trade_groups();
        auto *o = values.data() + flow_offset;
        for (int f = 0; f < flow::field_count; ++f) o[f] = cumulative_[f] - previous_[f];
        previous_ = cumulative_;
        o[flow::f_preclose] = preclose_;
        o[flow::f_open] = open_;
        o[flow::f_close] = close_;
        o[flow::f_high] = high_;
        o[flow::f_low] = low_;
        o[flow::f_hightau] = has_trade_ ? high_tau_ : -1;
        o[flow::f_lowtau] = has_trade_ ? low_tau_ : -1;
        o[flow::f_iszdt] = limitup_ > 0 && limitdown_ > 0 && (close_ > limitup_ - 0.01 || close_ < limitdown_ + 0.01);
        o[flow::f_nearzdt] = limitup_ > 0 && limitdown_ > 0 && (close_ > limitup_ - 0.01 * preclose_ || close_ < limitdown_ + 0.01 * preclose_);
        std::map<double, std::array<double, 2>> price_levels[2];
        active_.clear();
        for (const auto &[id, order] : orders_) {
            if (order.remaining <= 0) continue;
            active_.push_back(&order);
            auto &level = price_levels[order.side][order.value];
            level[0] += 1;
            level[1] += order.remaining;
        }
        const bool bid_exists = !price_levels[0].empty();
        const bool ask_exists = !price_levels[1].empty();
        const double bid = bid_exists ? price_levels[0].rbegin()->first : 0;
        const double ask = ask_exists ? price_levels[1].begin()->first : 0;
        const double mid = bid_exists && ask_exists ? (ask + bid) / 2 : bid_exists ? bid : ask_exists ? ask : 0;
        o[flow::f_mid] = mid;
        o[flow::f_spread] = bid_exists && ask_exists ? std::max(ask - bid, 0.01) : 0;
        const double clock = trading_clock(time);
        const double depth_mid = mid;
        const double depth_mid_cent = bid_exists && ask_exists ?
            (std::round(bid * 100) + std::round(ask * 100)) / 2 : std::round(mid * 100);
        for (const auto *ptr : active_) {
            const auto &order = *ptr;
            const int side = order.side;
            const double q = order.remaining;
            const double age = (clock - trading_clock(order.birth)) / second;
            const auto &total = flow::groups.total[side];
            o[total[0]] += 1;
            o[total[1]] += q;
            o[total[2]] += order.value * q;
            o[flow::groups.ages[side][0]] += age;
            o[flow::groups.ages[side][1]] += age * q;
            for (int k = 0; k < 3; ++k) {
                if (age <= std::array<int, 3>{5, 60, 600}[k]) {
                    const auto &idx = flow::groups.young[side][k];
                    o[idx[0]] += 1;
                    o[idx[1]] += q;
                    o[idx[2]] += order.value * q;
                }
                const double distance = std::array<double, 3>{0.002, 0.005, 0.01}[k];
                const double price_cent = std::round(order.value * 100);
                if (depth_mid > 0 && (side == 1 ? price_cent <= depth_mid_cent * (1 + distance) : price_cent >= depth_mid_cent * (1 - distance))) {
                    const auto &idx = flow::groups.depth[side][k];
                    o[idx[0]] += 1;
                    o[idx[1]] += q;
                    o[idx[2]] += age;
                    o[idx[3]] += age * q;
                }
            }
        }
        for (int side = 0; side < 2; ++side) {
            level_values_.clear();
            for (const auto &[price, value] : price_levels[side]) level_values_.push_back(value);
            if (side == 0) std::reverse(level_values_.begin(), level_values_.end());
            for (int k = 0; k < 3; ++k) {
                for (size_t j = 0; j < level_values_.size() && j < size_t(std::array<int, 3>{2, 5, 10}[k]); ++j) {
                    o[flow::groups.levels[side][k][0]] += level_values_[j][0];
                    o[flow::groups.levels[side][k][1]] += level_values_[j][1];
                }
            }
        }
        open_ = high_ = low_ = close_;
        high_tau_ = low_tau_ = 0;
        has_trade_ = false;
    }

    // --------------------------------------------------------------- row ----

    // Writes the completed row into `out`, applies the per-family masks and resets
    // the row accumulators. Rows 0 and 241 are call-auction rows.
    void finish_row(int row, int64_t frame) {
        const bool call = row == 0 || row == closing_row;
        out.fill(0);
        // algo: cancellations always, executions only in continuous rows.
        for (int f = 0; f < algo::feature_count; ++f) out[algo_offset + f] = algo_bar_[f];
        if (call) std::fill(out.begin() + algo_offset + algo::first_trade_column, out.begin() + auction_offset, nan);
        algo_bar_.fill(0);
        // auction: row 0 holds the opening leftovers, later rows their cancels and fills.
        std::fill(out.begin() + auction_offset, out.begin() + aggr_offset, nan);
        if (row == 0) {
            auction::Sides opening{};
            for (const auto &[id, order] : orders_) {
                if (order.opening && order.remaining > 0) opening[order.side].add(order.native, order.remaining);
            }
            write_auction(out, auction::Order, opening);
        } else if (row != closing_row) {
            write_auction(out, auction::Cancel, auction_cancels_);
            write_auction(out, auction::Trade, auction_trades_);
        }
        auction_cancels_ = auction::Sides{};
        auction_trades_ = auction::Sides{};
        // aggr: continuous rows only; the afternoon restarts its predecessor at 13:00.
        aggr_finish();
        for (int m = 0; m < aggr::measure_count; ++m) {
            const double bid = aggr_bar_[0].values[m];
            const double ask = aggr_bar_[1].values[m];
            out[aggr_offset + aggr::index(0, m)] = call ? nan : bid;
            out[aggr_offset + aggr::index(1, m)] = call ? nan : ask;
            out[aggr_offset + aggr::index(2, m)] = call ? nan : bid + ask;
        }
        aggr_bar_ = {};
        if (row == am_last_row) aggr_previous_ = pm_open;
        // idt
        for (int f = 0; f < idt::feature_count; ++f) out[idt_offset + f] = call ? nan : idt_bar_[f];
        idt_bar_.fill(0);
        for (auto &ids : counted_) ids.clear();
        // micro
        micro_finish(frame, out);
        if (call) std::fill(out.begin() + micro_offset, out.begin() + flow_offset, nan);
        // flow
        flow_finish(frame, out);
        origin_ = frame;
    }

    static void write_auction(Values &values, int kind, const auction::Sides &sides) {
        for (int measure = 0; measure < 3; ++measure) {
            const double bid = sides[0].values[measure];
            const double ask = sides[1].values[measure];
            values[auction_offset + auction::index(kind, 0, measure)] = bid;
            values[auction_offset + auction::index(kind, 1, measure)] = ask;
            values[auction_offset + auction::index(kind, 2, measure)] = bid + ask;
        }
    }

    // ------------------------------------------------------------- state ----

    bool shanghai_ = false;
    int row_ = -1;
    bool split_done_ = false;
    int64_t origin_ = am_open;
    uint64_t max_order_id_ = 0;

    std::unordered_map<uint64_t, Order> orders_;
    std::vector<uint64_t> dead_;

    // algo
    std::array<double, algo::feature_count> algo_bar_{};
    std::array<algo::TradeCounts, algo::trade_groups> trade_counts_;

    // auction
    auction::Sides auction_cancels_{};
    auction::Sides auction_trades_{};

    // aggr
    std::array<std::unordered_map<uint64_t, aggr::Aggressor>, 2> aggr_pending_;
    std::vector<const aggr::Aggressor *> aggr_ordered_;
    std::array<aggr::Moments, 2> aggr_bar_{};
    int64_t aggr_previous_ = am_open;

    // idt
    std::array<double, idt::feature_count> idt_bar_{};
    std::unordered_map<uint64_t, idt::FrameFills> fills_;
    std::vector<idt::Cancelled> cancels_;
    std::vector<idt::Registered> registered_;
    std::vector<idt::PendingLeg> pending_legs_;
    std::array<std::unordered_set<uint64_t>, 2> counted_;
    std::array<double, 2> last_quote_{nan, nan};

    // micro
    std::array<double, micro::feature_count> micro_bar_{};
    std::array<std::map<int64_t, Level>, 2> levels_;
    std::array<int64_t, 2> limit_{-1, -1};
    std::array<int64_t, 2> best_price_{-1, -1};
    std::array<int64_t, 2> best_since_{0, 0};
    std::array<double, 6> tw_{};
    std::vector<std::pair<uint64_t, int64_t>> frame_cancels_;
    std::vector<uint64_t> marketable_;
    LastTrade last_trade_;
    LastTrade previous_trade_;
    int64_t clock_ = 0;
    int64_t cover_start_ = 0;
    int64_t cover_end_ = 0;
    uint64_t pending_id_ = 0;
    bool pending_ = false;

    // flow
    flow::Values cumulative_{};
    flow::Values previous_{};
    std::array<std::vector<flow::TradeGroup>, 2> trade_groups_;
    uint64_t last_trade_id_[2] = {0, 0};
    std::vector<flow::FillRecord> fills_records_;
    flow::Segment segment_;
    flow::Run run_;
    int previous_side_ = -1;
    int64_t previous_event_[2][3] = {{-1000000000000000000LL, -1000000000000000000LL, -1000000000000000000LL},
                                     {-1000000000000000000LL, -1000000000000000000LL, -1000000000000000000LL}};
    double limitup_ = 0;
    double limitdown_ = 0;
    double preclose_ = 0;
    double close_ = 0;
    double open_ = 0;
    double high_ = 0;
    double low_ = 0;
    double high_tau_ = 0;
    double low_tau_ = 0;
    bool has_trade_ = false;
    double previous_frame_close_ = 0;
    std::vector<const Order *> active_;
    std::vector<std::array<double, 2>> level_values_;
};

} // namespace feature::mbo
