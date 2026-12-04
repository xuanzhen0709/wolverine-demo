#include "engine.hpp"
#include "../parquet_writer.hpp"

#include <algorithm>
#include <cstdio>
#include <filesystem>
#include <memory>
#include <string>
#include <unordered_set>
#include <vector>
#include <wolverine/signal.hpp>

namespace feature::mbo {

class Signal {
public:
    void initialize(const Config *config) {
        output_dir_ = (*config)["output_dir"].as<std::string>();
        validation_symbols_ = (*config)["validation_symbols"].as<std::vector<std::string>>(std::vector<std::string>{});
        diag_csv_ = (*config)["diag_csv"].as<bool>(false);
        std::filesystem::create_directories(output_dir_);
    }

    void on_sod(const SodEvent *ev) {
        date_ = ev->date;
        states_.clear();
        states_.resize(ev->ins_nr);
        selected_.clear();
        secids_.clear();
        const std::unordered_set<std::string> requested(validation_symbols_.begin(), validation_symbols_.end());
        for (uint16_t ins = 0; ins < ev->ins_nr; ++ins) {
            const auto *ms = ev->ms[ins];
            const std::string exchange(ms->exchange);
            const std::string code(ms->instrument);
            states_[ins].start(exchange == "SH", ms->limitup, ms->limitdown);
            if (!requested.empty() && !requested.contains(code + "." + exchange)) continue;
            selected_.push_back(ins);
            // Same numeric identifiers as fctdemo: SZ=1xxxxxx, SH=2xxxxxx.
            secids_.push_back((exchange == "SH" ? 2000000 : 1000000) + std::stoi(code));
        }
        path_ = output_dir_ + "/" + std::to_string(date_) + ".parquet";
        writer_ = std::make_unique<::feature::ParquetWriter>(path_ + ".partial", column_names());
        columns_.assign(id_columns + feature_count, std::vector<double>(selected_.size()));
        std::fill(columns_[0].begin(), columns_[0].end(), date_);
        columns_[1] = secids_;
        rows_written_ = 0;
    }

    void on_cs_mbo(const CsMboEvent *ev) {
        const Frame frame(ev);
        const int64_t t = ev->exchtime;
        const int completed = completed_row(t);
        #pragma omp parallel for schedule(dynamic, 32)
        for (size_t k = 0; k < selected_.size(); ++k) {
            thread_local std::vector<uint64_t> cancel_seq;
            states_[selected_[k]].process_frame(frame, selected_[k], t, cancel_seq);
        }
        if (completed < 0) return;
        while (rows_written_ < completed) write_empty();
        for (size_t k = 0; k < selected_.size(); ++k) {
            const auto &values = states_[selected_[k]].out;
            for (int f = 0; f < feature_count; ++f) columns_[f + id_columns][k] = values[f];
        }
        write_row();
    }

    void on_eod(const EodEvent *) {
        if (!writer_) return;
        while (rows_written_ < row_count) write_empty();
        writer_->close();
        writer_.reset();
        std::filesystem::rename(path_ + ".partial", path_);
        uint64_t cancels = 0, legs = 0, duplicates = 0, negative = 0, held = 0, late = 0;
        uint64_t self_ioc = 0, self_late = 0, late_trades = 0;
        double crossed = 0;
        for (auto ins : selected_) {
            const auto &s = states_[ins];
            cancels += s.missing_cancels;
            legs += s.missing_legs;
            duplicates += s.duplicate_orders;
            negative += s.negative_remaining;
            held += s.held_orders;
            late += s.late_booked;
            self_ioc += s.pending_self_cancel_ioc;
            self_late += s.pending_self_cancel_late;
            late_trades += s.late_trades;
            crossed += s.crossed_seconds;
        }
        if (diag_csv_) write_diag();
        std::printf("feature.mbo date=%u stocks=%zu rows=%d missing_cancels=%llu missing_legs=%llu duplicate_orders=%llu "
            "negative_remaining=%llu held_orders=%llu late_booked=%llu crossed_book_seconds=%.1f "
            "pending_self_cancel_ioc=%llu pending_self_cancel_late=%llu late_trades=%llu\n",
            date_, selected_.size(), rows_written_,
            static_cast<unsigned long long>(cancels), static_cast<unsigned long long>(legs),
            static_cast<unsigned long long>(duplicates), static_cast<unsigned long long>(negative),
            static_cast<unsigned long long>(held), static_cast<unsigned long long>(late), crossed,
            static_cast<unsigned long long>(self_ioc), static_cast<unsigned long long>(self_late),
            static_cast<unsigned long long>(late_trades));
    }

private:
    // One line per selected stock with the per-instrument reconstruction counters.
    void write_diag() const {
        const std::string path = output_dir_ + "/" + std::to_string(date_) + ".diag.csv";
        FILE *out = std::fopen(path.c_str(), "w");
        std::fprintf(out, "secID,missing_cancels,missing_legs,duplicate_orders,negative_remaining,held_orders,late_booked,"
            "crossed_seconds,pending_self_cancel_ioc,pending_self_cancel_late,late_trades\n");
        for (size_t k = 0; k < selected_.size(); ++k) {
            const auto &s = states_[selected_[k]];
            std::fprintf(out, "%.0f,%llu,%llu,%llu,%llu,%llu,%llu,%.3f,%llu,%llu,%llu\n", columns_[1][k],
                static_cast<unsigned long long>(s.missing_cancels), static_cast<unsigned long long>(s.missing_legs),
                static_cast<unsigned long long>(s.duplicate_orders), static_cast<unsigned long long>(s.negative_remaining),
                static_cast<unsigned long long>(s.held_orders), static_cast<unsigned long long>(s.late_booked),
                s.crossed_seconds, static_cast<unsigned long long>(s.pending_self_cancel_ioc),
                static_cast<unsigned long long>(s.pending_self_cancel_late), static_cast<unsigned long long>(s.late_trades));
        }
        std::fclose(out);
    }

    void write_row() {
        std::fill(columns_[2].begin(), columns_[2].end(), time_tag(rows_written_));
        writer_->append(columns_);
        ++rows_written_;
    }

    void write_empty() {
        for (int f = 0; f < feature_count; ++f) std::fill(columns_[f + id_columns].begin(), columns_[f + id_columns].end(), nan);
        write_row();
    }

    uint32_t date_ = 0;
    int rows_written_ = 0;
    bool diag_csv_ = false;
    std::string output_dir_;
    std::string path_;
    std::vector<std::string> validation_symbols_;
    std::vector<uint16_t> selected_;
    std::vector<double> secids_;
    std::vector<Instrument> states_;
    std::vector<std::vector<double>> columns_;
    std::unique_ptr<::feature::ParquetWriter> writer_;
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
    ops->on_cs_mbo = [](void *p, const CsMboEvent *e) { static_cast<Signal *>(p)->on_cs_mbo(e); };
    ops->on_destroy = [](void *p) { delete static_cast<Signal *>(p); };
}
