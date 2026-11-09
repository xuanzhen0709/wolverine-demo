#pragma once

#include <bit>
#include <cstdint>
#include <fstream>
#include <string>
#include <string_view>
#include <vector>
#include <zstd.h>

namespace mbo::base {

// The output schema only needs required DOUBLE columns. This small writer emits
// standard Parquet v1 PLAIN data pages, ZSTD compression and a Thrift Compact
// footer. IEEE NaN is stored as a double value, not as a Parquet null.
namespace compact {

enum Type : uint8_t { I32 = 5, I64 = 6, Binary = 8, List = 9, Struct = 12 };

class Encoder {
public:
    std::string bytes;

    void byte(uint8_t value) { bytes.push_back(static_cast<char>(value)); }

    void varint(uint64_t value) {
        while (value >= 128) {
            byte(static_cast<uint8_t>(value) | 128);
            value >>= 7;
        }
        byte(static_cast<uint8_t>(value));
    }

    void integer(int64_t value) {
        varint((static_cast<uint64_t>(value) << 1) ^ static_cast<uint64_t>(value >> 63));
    }

    void binary(std::string_view value) {
        varint(value.size());
        bytes.append(value);
    }

    void field(int id, Type type) {
        const int delta = id - previous_;
        byte(static_cast<uint8_t>((delta << 4) | type));
        previous_ = id;
    }

    void i32(int id, int32_t value) { field(id, I32); integer(value); }
    void i64(int id, int64_t value) { field(id, I64); integer(value); }
    void text(int id, std::string_view value) { field(id, Binary); binary(value); }

    void list(int id, size_t count, Type type) {
        field(id, List);
        if (count < 15) {
            byte(static_cast<uint8_t>((count << 4) | type));
        } else {
            byte(static_cast<uint8_t>(0xf0 | type));
            varint(count);
        }
    }

    void begin() { parents_.push_back(previous_); previous_ = 0; }
    void structure(int id) { field(id, Struct); begin(); }

    void end() {
        byte(0);
        previous_ = parents_.back();
        parents_.pop_back();
    }

private:
    int previous_ = 0;
    std::vector<int> parents_;
};

} // namespace compact

class ParquetWriter {
public:
    explicit ParquetWriter(const std::string &path, const std::vector<std::string> &names)
        : file_(path, std::ios::binary), names_(names) {
        static_assert(std::endian::native == std::endian::little);
        file_.write("PAR1", 4);
    }

    void append(const std::vector<std::vector<double>> &columns) {
        RowGroup group;
        group.rows = columns.front().size();
        for (const auto &column : columns) {
            const size_t raw_size = column.size() * sizeof(double);
            std::string compressed(ZSTD_compressBound(raw_size), '\0');
            compressed.resize(ZSTD_compress(compressed.data(), compressed.size(),
                                            column.data(), raw_size, 3));
            compact::Encoder header;
            header.begin();
            header.i32(1, 0); // DATA_PAGE
            header.i32(2, static_cast<int32_t>(raw_size));
            header.i32(3, static_cast<int32_t>(compressed.size()));
            header.structure(5); // DataPageHeader
            header.i32(1, static_cast<int32_t>(column.size()));
            header.i32(2, 0); // PLAIN
            header.i32(3, 3); // RLE definition levels (required: no level bytes)
            header.i32(4, 3); // RLE repetition levels (flat: no level bytes)
            header.end();
            header.end();
            const int64_t offset = static_cast<int64_t>(file_.tellp());
            file_.write(header.bytes.data(), header.bytes.size());
            file_.write(compressed.data(), compressed.size());
            group.chunks.push_back({offset,
                static_cast<int64_t>(header.bytes.size() + raw_size),
                static_cast<int64_t>(header.bytes.size() + compressed.size())});
        }
        rows_ += group.rows;
        groups_.push_back(std::move(group));
    }

    void close() {
        using namespace compact;
        Encoder footer;
        footer.begin();
        footer.i32(1, 1); // FileMetaData.version
        footer.list(2, names_.size() + 1, Struct);
        footer.begin();
        footer.text(4, "schema");
        footer.i32(5, static_cast<int32_t>(names_.size()));
        footer.end();
        for (const auto &name : names_) {
            footer.begin();
            footer.i32(1, 5); // DOUBLE
            footer.i32(3, 0); // REQUIRED
            footer.text(4, name);
            footer.end();
        }
        footer.i64(3, rows_);
        footer.list(4, groups_.size(), Struct);
        for (const auto &group : groups_) {
            footer.begin();
            footer.list(1, group.chunks.size(), Struct);
            int64_t raw_total = 0;
            int64_t compressed_total = 0;
            for (size_t col = 0; col < group.chunks.size(); ++col) {
                const auto &chunk = group.chunks[col];
                raw_total += chunk.raw_bytes;
                compressed_total += chunk.compressed_bytes;
                footer.begin(); // ColumnChunk
                footer.i64(2, chunk.offset);
                footer.structure(3); // ColumnMetaData
                footer.i32(1, 5); // DOUBLE
                footer.list(2, 2, I32);
                footer.integer(0); // PLAIN
                footer.integer(3); // RLE
                footer.list(3, 1, Binary);
                footer.binary(names_[col]);
                footer.i32(4, 6); // ZSTD
                footer.i64(5, group.rows);
                footer.i64(6, chunk.raw_bytes);
                footer.i64(7, chunk.compressed_bytes);
                footer.i64(9, chunk.offset);
                footer.end();
                footer.end();
            }
            footer.i64(2, raw_total);
            footer.i64(3, group.rows);
            footer.i64(6, compressed_total);
            footer.end();
        }
        footer.text(6, "wolverine mbo.trade");
        footer.end();
        file_.write(footer.bytes.data(), footer.bytes.size());
        const uint32_t length = static_cast<uint32_t>(footer.bytes.size());
        file_.write(reinterpret_cast<const char *>(&length), sizeof(length));
        file_.write("PAR1", 4);
        file_.close();
    }

private:
    struct Chunk {
        int64_t offset;
        int64_t raw_bytes;
        int64_t compressed_bytes;
    };
    struct RowGroup {
        int64_t rows;
        std::vector<Chunk> chunks;
    };

    std::ofstream file_;
    std::vector<std::string> names_;
    std::vector<RowGroup> groups_;
    int64_t rows_ = 0;
};

} // namespace mbo::trade
