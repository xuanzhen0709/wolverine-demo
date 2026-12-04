#pragma once

#include "columns.hpp"
#include "schedule.hpp"

#include <cstdint>
#include <vector>

// Shared per-order record and the price-level book used by every family.
namespace feature::mbo {

// Message quotes carried on order/cancel records, in cents (0 = missing).
struct Quote {
    int64_t bid = 0;
    int64_t ask = 0;
    int64_t bid_size = 0;
    int64_t ask_size = 0;
    double bid_price = nan; // raw doubles for families that value in prices
    double ask_price = nan;

    Quote(double bp, int64_t bv, double ap, int64_t av)
        : bid(valid_price(bp) ? cents(bp) : 0), ask(valid_price(ap) ? cents(ap) : 0),
          bid_size(bv), ask_size(av), bid_price(bp), ask_price(ap) {}

    int64_t own(int side) const { return side == 0 ? bid : ask; }
    int64_t own_size(int side) const { return side == 0 ? bid_size : ask_size; }
    int64_t opposite(int side) const { return side == 0 ? ask : bid; }
};

// One record per order id. Lifetime fields are written once by the engine; the
// family-specific flags are set by the family that owns them.
struct Order {
    int64_t birth = 0;       // message time of the order
    int64_t original = 0;
    int64_t remaining = 0;
    int64_t filled = 0;
    int64_t aggressive = 0;  // quantity filled as aggressor (micro)
    int64_t first_fill = -1; // first passive fill time (micro)
    int64_t last_fill = -1;  // latest fill time, either role (micro)
    int64_t last_price = 0;  // cents of the latest fill (micro)
    int64_t price = 0;       // native limit in cents; 0 for zero-price orders
    int64_t quote = 0;       // own-side message quote at entry, cents (micro)
    int64_t level = 0;       // resting price in cents while booked (micro)
    double native = 0;       // native limit price as sent; 0 for zero-price orders
    double value = 0;        // flow: native price, else estimate that follows fills
    int32_t slot = -1;       // FIFO slot in the resting level, -1 when not booked (micro)
    int32_t cancel_row = -1; // auction: row stamp of the last counted cancel
    int32_t trade_row = -1;  // auction: row stamp of the last counted passive fill
    int8_t side = 0;
    uint8_t cell = idt::cell_count; // idt class; cell_count = untracked
    bool legacy = false;     // submitted before 09:30 (micro)
    bool zero = false;
    bool cancelled = false;
    bool passive_seen = false; // flow: first passive execution already counted
    bool replace = false;    // idt: fast cancel-replace
    bool tracked = false;    // idt: registered as a continuous-session order
    bool opening = false;    // auction: submitted before 09:25
};

// One price level: FIFO of resting orders with a Fenwick tree over their resting quantity.
struct Level {
    int64_t total = 0;
    int count = 0;
    std::vector<uint64_t> ids;
    std::vector<int64_t> qty;
    std::vector<int64_t> tree;

    int64_t ahead(size_t slot) const {
        int64_t sum = 0;
        for (size_t i = slot; i > 0; i &= i - 1) sum += tree[i - 1];
        return sum;
    }

    void change(size_t slot, int64_t delta) {
        qty[slot] += delta;
        total += delta;
        for (size_t i = slot + 1; i <= tree.size(); i += i & (~i + 1)) tree[i - 1] += delta;
    }

    int32_t push(uint64_t id, int64_t q) {
        const size_t i = tree.size() + 1;
        int64_t node = q;
        for (size_t j = i - 1; j > i - (i & (~i + 1)); j &= j - 1) node += tree[j - 1];
        ids.push_back(id);
        qty.push_back(q);
        tree.push_back(node);
        total += q;
        ++count;
        return static_cast<int32_t>(i - 1);
    }

    void rebuild() {
        tree = qty;
        for (size_t i = 1; i <= tree.size(); ++i) {
            const size_t j = i + (i & (~i + 1));
            if (j <= tree.size()) tree[j - 1] += tree[i - 1];
        }
    }
};

} // namespace feature::mbo
