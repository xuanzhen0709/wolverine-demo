add_wolverine_library(
    NAME mbo
    USER feature
    TYPE signal
    SRCS mbo.cpp
    LIBS zstd
)

target_compile_options(wlsig-feature-mbo PRIVATE -fopenmp)
target_link_options(wlsig-feature-mbo PRIVATE -fopenmp)

add_wolverine_library(
    NAME snapshot
    USER feature
    TYPE signal
    SRCS snapshot.cpp
    LIBS zstd
)
target_compile_options(wlsig-feature-snapshot PRIVATE -fopenmp)
target_link_options(wlsig-feature-snapshot PRIVATE -fopenmp)
