#include "mbo.hpp"
#include "../mbo/base/parquet_writer.hpp"

#include <cstdio>
#include <filesystem>
#include <memory>
#include <string>
#include <unordered_set>
#include <wolverine/signal.hpp>
#include <wolverine/event_traits.hpp>

namespace feature::mbo {

using namespace cfi::wolverine;

template <typename Fields, typename F>
Fields quote_fields(const CsMboEvent *ev) {
    Fields fields{};
    fields.cnt = CsMboUtils::get_fld<F::Cnt>(ev);
    fields.exchtime = CsMboUtils::get_fld<F::Exchtime>(ev);
    fields.price = CsMboUtils::get_fld<F::Price>(ev);
    fields.qty = CsMboUtils::get_fld<F::Qty>(ev);
    fields.side = CsMboUtils::get_fld<F::Side>(ev);
    fields.orderid = CsMboUtils::get_fld<F::OrderId>(ev);
    fields.bid_price = CsMboUtils::get_fld<F::BidPrice>(ev);
    fields.ask_price = CsMboUtils::get_fld<F::AskPrice>(ev);
    return fields;
}

class Signal {
public:
    void initialize(const Config *config) {
        output_dir_ = (*config)["output_dir"].as<std::string>();
        validation_symbols_ = (*config)["validation_symbols"].as<std::vector<std::string>>(std::vector<std::string>{});
        std::filesystem::create_directories(output_dir_);
    }

    void on_sod(const SodEvent *ev) {
        if (date_ == ev->date) return;
        date_ = ev->date;
        origin_ = opening;
        states_.clear();
        states_.resize(ev->ins_nr);
        selected_.clear();
        secids_.clear();
        const std::unordered_set<std::string> requested(validation_symbols_.begin(), validation_symbols_.end());
        for (uint16_t ins = 0; ins < ev->ins_nr; ++ins) {
            const auto *ms = ev->ms[ins];
            const std::string exchange(ms->exchange);
            const std::string code(ms->instrument);
            states_[ins].start(ms->limitup, ms->limitdown);
            if (!requested.empty() && !requested.contains(code + "." + exchange)) continue;
            selected_.push_back(ins);
            secids_.push_back((exchange == "SH" ? 2000000 : 1000000) + std::stoi(code));
        }
        std::vector<std::string> names{"date", "secID", "timeTag"};
        for (auto name : field_names) names.emplace_back(name);
        path_ = output_dir_ + "/" + std::to_string(date_) + ".parquet";
        writer_ = std::make_unique<::mbo::base::ParquetWriter>(path_ + ".partial", names);
        columns_.assign(field_count + 3, std::vector<double>(selected_.size()));
        std::fill(columns_[0].begin(), columns_[0].end(), date_);
        columns_[1] = secids_;
        rows_written_ = 0;
    }

    void on_snapshot(const CsSnapshotEvent *ev) {
        using F = CsSnapshotEvent::FldType;
        const auto *last = CsSnapshotUtils::get_fld<F::last_price>(ev);
        for (auto ins : selected_) {
            states_[ins].set_snapshot(ev->exchtime, last[ins]);
        }
    }

    void on_mbo(const CsMboEvent *ev) {
        const auto order = quote_fields<CsMboEvent::Order, CsMboEvent::OrderFldType>(ev);
        const auto cancel = quote_fields<CsMboEvent::Cancel, CsMboEvent::CancelFldType>(ev);
        using T = CsMboEvent::TradeFldType;
        const auto *count = CsMboUtils::get_fld<T::Cnt>(ev);
        const auto *time = CsMboUtils::get_fld<T::Exchtime>(ev);
        const auto *price = CsMboUtils::get_fld<T::Price>(ev);
        const auto *quantity = CsMboUtils::get_fld<T::Qty>(ev);
        const auto *side = CsMboUtils::get_fld<T::Side>(ev);
        const auto *bidid = CsMboUtils::get_fld<T::BidId>(ev);
        const auto *askid = CsMboUtils::get_fld<T::AskId>(ev);
        const auto *phase = CsMboUtils::get_fld<T::TradingPhase>(ev);
        const auto tau = [this](int64_t time) {
            return std::clamp(double(time - origin_) / minute, 0.0, 1.0);
        };
        #pragma omp parallel for schedule(dynamic, 32)
        for (size_t position = 0; position < selected_.size(); ++position) {
            const auto ins = selected_[position];
            auto &state = states_[ins];
            const double previous_frame_close = state.close;
            // The entire 09:30 frame belongs to the opening row.
            for (uint32_t j = 0; j < order.cnt[ins]; ++j) {
                state.order(order.orderid[ins][j], order.side[ins][j] == Side::BID ? 0 : 1,
                    order.exchtime[ins][j], order.price[ins][j], order.qty[ins][j],
                    order.bid_price[ins][j], order.ask_price[ins][j], tau(order.exchtime[ins][j]));
            }
            for (uint32_t j = 0; j < cancel.cnt[ins]; ++j) {
                state.cancel(cancel.orderid[ins][j], cancel.side[ins][j] == Side::BID ? 0 : 1,
                    cancel.exchtime[ins][j], cancel.price[ins][j], cancel.qty[ins][j],
                    cancel.bid_price[ins][j], cancel.ask_price[ins][j], tau(cancel.exchtime[ins][j]),
                    previous_frame_close);
            }
            for (uint32_t j = 0; j < count[ins]; ++j) {
                state.trade(bidid[ins][j], askid[ins][j], side[ins][j] == Side::BID ? 0 : 1,
                    time[ins][j], price[ins][j], quantity[ins][j], static_cast<int>(phase[ins][j]),
                    ev->exchtime == opening && static_cast<int>(phase[ins][0]) == 1,
                    tau(time[ins][j]));
            }
        }
        const int row = output_row(ev->exchtime);
        if (row >= 0) {
            while (rows_written_ < row) write_empty(rows_written_);
            #pragma omp parallel for schedule(dynamic, 32)
            for (size_t k = 0; k < selected_.size(); ++k) {
                const auto values = states_[selected_[k]].finish(ev->exchtime);
                for (int f = 0; f < field_count; ++f) columns_[f + 3][k] = values[f];
            }
            write_row(row);
        }
        if (ev->exchtime % minute == 0) origin_ = ev->exchtime;
    }

    void on_eod(const EodEvent *) {
        // Each input feed emits EOD; publish the shared daily output once.
        if (!writer_) return;
        while (rows_written_ < 241) write_empty(rows_written_);
        writer_->close();
        writer_.reset();
        std::filesystem::rename(path_ + ".partial", path_);
        uint64_t missing = 0, duplicates = 0, negative = 0;
        for (auto ins : selected_) {
            missing += states_[ins].missing_order_events;
            duplicates += states_[ins].duplicate_orders;
            negative += states_[ins].negative_remaining;
        }
        std::printf("feature.mbo date=%u stocks=%zu rows=%d missing_order_events=%llu duplicate_orders=%llu negative_remaining=%llu\n",
            date_, selected_.size(), rows_written_, static_cast<unsigned long long>(missing),
            static_cast<unsigned long long>(duplicates), static_cast<unsigned long long>(negative));
    }

private:
    void write_row(int row) {
        std::fill(columns_[2].begin(), columns_[2].end(), time_tag(row));
        writer_->append(columns_);
        ++rows_written_;
        if (row % 30 == 0) std::fprintf(stderr, "feature.mbo date=%u row=%d/240 stocks=%zu\n", date_, row, selected_.size());
    }

    void write_empty(int row) {
        for (int f = 0; f < field_count; ++f) std::fill(columns_[f + 3].begin(), columns_[f + 3].end(), nan);
        write_row(row);
    }

    std::string output_dir_;
    std::string path_;
    std::vector<std::string> validation_symbols_;
    uint32_t date_ = 0;
    int64_t origin_ = opening;
    int rows_written_ = 0;
    std::vector<Instrument> states_;
    std::vector<uint16_t> selected_;
    std::vector<double> secids_;
    std::vector<std::vector<double>> columns_;
    std::unique_ptr<::mbo::base::ParquetWriter> writer_;
};

} // namespace feature::mbo

extern "C" void on_create(void **ptr, cfi::wolverine::SignalOps *ops) {
    using namespace cfi::wolverine;
    using feature::mbo::Signal;
    *ptr = new Signal;
    *ops = {};
    ops->initialize = [](void *p, const Config *c) { static_cast<Signal *>(p)->initialize(c); };
    ops->set_apis = [](void *, SignalApis) {};
    ops->on_sod = [](void *p, const SodEvent *e) { static_cast<Signal *>(p)->on_sod(e); };
    ops->on_eod = [](void *p, const EodEvent *e) { static_cast<Signal *>(p)->on_eod(e); };
    ops->on_cs_mbo = [](void *p, const CsMboEvent *e) { static_cast<Signal *>(p)->on_mbo(e); };
    ops->on_cs_snapshot = [](void *p, const CsSnapshotEvent *e) { static_cast<Signal *>(p)->on_snapshot(e); };
    ops->on_destroy = [](void *p) { delete static_cast<Signal *>(p); };
}
