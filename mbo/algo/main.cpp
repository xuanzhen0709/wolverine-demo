#include "features.hpp"
#include "parquet_writer.hpp"

#include <filesystem>
#include <memory>
#include <wolverine/signal.hpp>

namespace mbo::algo {

class Signal {
public:
    void initialize(const Config *config) {
        output_dir_ = (*config)["output_dir"].as<std::string>();
        std::filesystem::create_directories(output_dir_);
    }

    void on_sod(const SodEvent *ev) {
        date_ = ev->date;
        secids_.clear();
        std::vector<bool> shanghai;
        for (uint16_t ins = 0; ins < ev->ins_nr; ++ins) {
            const auto *ms = ev->ms[ins];
            const bool sh = std::string_view(ms->exchange) == "SH";
            secids_.push_back(std::stoi(ms->instrument) + (sh ? 2000000 : 1000000));
            shanghai.push_back(sh);
        }
        features_.start(date_, shanghai);
        const auto names = column_names();
        path_ = output_dir_ + "/" + std::to_string(date_) + ".parquet";
        writer_ = std::make_unique<ParquetWriter>(path_ + ".partial", names);
        data_.assign(names.size(), std::vector<double>(secids_.size()));
        std::fill(data_[0].begin(), data_[0].end(), date_);
        data_[1] = secids_;
    }

    void on_cs_mbo(const CsMboEvent *ev) {
        features_.on_mbo(ev);
        const int row = completed_row(ev->exchtime);
        if (row < 0) return;
        if (row == 240) {
            write_row(238);
            write_row(239);
        }
        // The label's last frame has been processed. No future frame is needed
        // to finalize these values, and this row is appended exactly once.
        write_row(row);
    }

    void on_eod(const EodEvent *) {
        writer_->close();
        writer_.reset();
        std::filesystem::rename(path_ + ".partial", path_);
    }

private:
    void write_row(int row) {
        std::fill(data_[2].begin(), data_[2].end(), time_tag(row));
        for (size_t ins = 0; ins < secids_.size(); ++ins) {
            const auto values = features_.result(row, ins);
            for (int col = 0; col < feature_count; ++col) data_[col + 3][ins] = values[col];
        }
        writer_->append(data_);
    }

    uint32_t date_ = 0;
    std::string output_dir_;
    std::string path_;
    std::vector<double> secids_;
    std::vector<std::vector<double>> data_;
    std::unique_ptr<ParquetWriter> writer_;
    Features features_;
};

} // namespace mbo::algo

extern "C" void on_create(void **ptr, cfi::wolverine::SignalOps *ops) {
    using namespace cfi::wolverine;
    using mbo::algo::Signal;
    *ptr = new Signal;
    *ops = {};
    ops->initialize = [](void *p, const Config *c) { static_cast<Signal *>(p)->initialize(c); };
    ops->set_apis = [](void *, SignalApis) {};
    ops->on_sod = [](void *p, const SodEvent *e) { static_cast<Signal *>(p)->on_sod(e); };
    ops->on_eod = [](void *p, const EodEvent *e) { static_cast<Signal *>(p)->on_eod(e); };
    ops->on_cs_mbo = [](void *p, const CsMboEvent *e) { static_cast<Signal *>(p)->on_cs_mbo(e); };
    ops->on_destroy = [](void *p) { delete static_cast<Signal *>(p); };
}
