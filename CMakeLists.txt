cmake_minimum_required(VERSION 3.16)
project(pgm_sqlite_vtab LANGUAGES C CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
option(PGM_BUILD_SQLITE "Build the SQLite virtual table and benchmarks" ON)
option(PGM_BUILD_DUCKDB "Build the embedded DuckDB read benchmark" OFF)
option(PGM_PROFILE_SEEKS "Instrument lower-bound calls in the SQL study executables" OFF)

if(NOT CMAKE_BUILD_TYPE)
    set(CMAKE_BUILD_TYPE Release)
endif()

# Common include paths for PGM-index (static header-only) and STX B-tree
set(STUDY_INCLUDES
    ${CMAKE_CURRENT_SOURCE_DIR}/src
    ${CMAKE_CURRENT_SOURCE_DIR}/third_party/PGM-index/include
    ${CMAKE_CURRENT_SOURCE_DIR}/third_party/SOSD/competitors/stx-btree-0.9/include
)
set(COMMON_INCLUDES ${STUDY_INCLUDES} ${CMAKE_CURRENT_SOURCE_DIR}/third_party/sqlite)
set(PGM_INDEX_REVISION "c6fcf3d34e55eb0061b01e2f49dfcbdb711f1407")
set(SOSD_REVISION "f52f4cba01dfcd37f1574551fccef00198863b88")

if(PGM_BUILD_SQLITE)
    # Compile SQLite amalgamation from source with virtual table and dbstat support enabled
    add_library(sqlite3_amalgamation STATIC
        third_party/sqlite/sqlite3.c
    )
    target_include_directories(sqlite3_amalgamation PUBLIC
        third_party/sqlite
    )
    target_compile_definitions(sqlite3_amalgamation PUBLIC
        SQLITE_ENABLE_DBSTAT_VTAB=1
        SQLITE_ENABLE_MATH_FUNCTIONS=1
        SQLITE_DEFAULT_MEMSTATUS=0
        SQLITE_OMIT_DEPRECATED=1
        SQLITE_THREADSAFE=1
    )
    target_compile_options(sqlite3_amalgamation PRIVATE -O3)
    find_package(Threads REQUIRED)
    target_link_libraries(sqlite3_amalgamation PUBLIC Threads::Threads ${CMAKE_DL_LIBS})
    if(UNIX AND NOT APPLE)
        target_link_libraries(sqlite3_amalgamation PUBLIC m)
    endif()

    # 1. Loadable SQLite extension shared library (libpgm_vtab.so / libpgm_vtab.dylib)
    add_library(pgm_vtab_ext SHARED
        src/pgm_vtab.cpp
        src/dataset.cpp
    )
    target_include_directories(pgm_vtab_ext PRIVATE ${COMMON_INCLUDES})
    target_compile_definitions(pgm_vtab_ext PRIVATE PGM_VTAB_LOADABLE_EXT=1)
    target_compile_options(pgm_vtab_ext PRIVATE -O3)
    set_target_properties(pgm_vtab_ext PROPERTIES OUTPUT_NAME "pgm_vtab")
    if(APPLE)
        target_link_options(pgm_vtab_ext PRIVATE "-Wl,-undefined,dynamic_lookup")
    endif()

    # 2. Main benchmark and verification executable
    add_executable(pgm_sqlite_bench
        src/benchmark.cpp
        src/pgm_vtab.cpp
        src/dataset.cpp
        src/hw_info.cpp
    )
    target_include_directories(pgm_sqlite_bench PRIVATE ${COMMON_INCLUDES})
    target_compile_options(pgm_sqlite_bench PRIVATE -O3)
    target_compile_definitions(pgm_sqlite_bench PRIVATE
        PGM_INDEX_REVISION="${PGM_INDEX_REVISION}"
        SOSD_REVISION="${SOSD_REVISION}"
    )
    target_link_libraries(pgm_sqlite_bench PRIVATE sqlite3_amalgamation)

    add_executable(pgm_index_study src/index_study.cpp src/pgm_vtab.cpp src/dataset.cpp src/study.cpp)
    target_include_directories(pgm_index_study PRIVATE ${COMMON_INCLUDES})
    target_link_libraries(pgm_index_study PRIVATE sqlite3_amalgamation)

    # 3. Standalone SQLite CLI shell built from the same amalgamation source
    add_executable(sqlite3_shell
        third_party/sqlite/shell.c
    )
    target_include_directories(sqlite3_shell PRIVATE third_party/sqlite)
    target_compile_options(sqlite3_shell PRIVATE -O3)
    target_link_libraries(sqlite3_shell PRIVATE sqlite3_amalgamation)
endif()

include(CTest)
if(PGM_BUILD_DUCKDB)
    add_subdirectory(src/duckdb)
endif()
if(PGM_PROFILE_SEEKS)
    foreach(study_target pgm_index_study pgm_duckdb_bench)
        if(TARGET ${study_target})
            target_compile_definitions(${study_target} PRIVATE PGM_PROFILE_SEEKS=1)
        endif()
    endforeach()
endif()
if(BUILD_TESTING)
    find_package(Python3 COMPONENTS Interpreter QUIET)
    if(Python3_Interpreter_FOUND)
        if(PGM_BUILD_SQLITE)
            add_test(NAME index_study COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/index_study.py"
                     $<TARGET_FILE:pgm_index_study> $<TARGET_FILE:sqlite3_shell> $<TARGET_FILE:pgm_vtab_ext>)
        endif()
        if(PGM_BUILD_DUCKDB)
            set(other_engine)
            if(PGM_BUILD_SQLITE)
                set(other_engine $<TARGET_FILE:pgm_index_study>)
            endif()
            add_test(NAME duckdb_study COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/duckdb_study.py"
                     $<TARGET_FILE:pgm_duckdb_bench> ${other_engine})
        endif()
    endif()
endif()
