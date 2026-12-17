#include <libpq-fe.h>

#include <cstdlib>
#include <filesystem>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

namespace fs = std::filesystem;
using Result = std::unique_ptr<PGresult, decltype(&PQclear)>;

void checked(PGconn* db, PGresult* raw, ExecStatusType expected) {
    Result result(raw, PQclear);
    if (!result || PQresultStatus(result.get()) != expected)
        throw std::runtime_error(result ? PQresultErrorMessage(result.get()) : PQerrorMessage(db));
}

int main(int argc, char** argv) {
    try {
        // Standard libpq settings (PGHOST, PGPORT, PGDATABASE, PGUSER, PGPASSFILE).
        std::unique_ptr<PGconn, decltype(&PQfinish)> db(PQconnectdb(""), PQfinish);
        if (!db || PQstatus(db.get()) != CONNECTION_OK)
            throw std::runtime_error(db ? PQerrorMessage(db.get()) : "could not allocate libpq connection");
        std::cout << "PostgreSQL " << PQparameterStatus(db.get(), "server_version") << std::endl;
        if (argc == 2 && std::string(argv[1]) == "--server-version") return 0;
        if (argc < 3 || argc % 2 == 0) throw std::invalid_argument("expected study option/value pairs");
        const char* override_path = std::getenv("PGM_POSTGRES_MODULE");
        const auto module = fs::canonical(override_path ? fs::path(override_path) :
            fs::absolute(argv[0]).parent_path() / PGM_MODULE_FILENAME).generic_string();
        std::unique_ptr<char, decltype(&PQfreemem)> escaped(
            PQescapeLiteral(db.get(), module.c_str(), module.size()), PQfreemem);
        if (!escaped) throw std::runtime_error(PQerrorMessage(db.get()));
        const std::string library(escaped.get());
        const std::string prepare =
            "BEGIN; SET LOCAL search_path = pg_catalog, pg_temp; SET LOCAL jit = off; "
            "SET LOCAL max_parallel_workers_per_gather = 0; SET LOCAL plan_cache_mode = force_generic_plan; "
            "CREATE FUNCTION pg_temp.pgm_reuse_point(bigint) RETURNS SETOF bigint AS " + library +
            ", 'pgm_reuse_point' LANGUAGE C STRICT STABLE PARALLEL UNSAFE; "
            "CREATE FUNCTION pg_temp.pgm_reuse_batch(bytea) RETURNS SETOF bigint AS " + library +
            ", 'pgm_reuse_batch' LANGUAGE C STRICT STABLE PARALLEL UNSAFE; "
            "CREATE FUNCTION pg_temp.pgm_reuse_run(text,text[]) RETURNS void AS " + library +
            ", 'pgm_reuse_run' LANGUAGE C STRICT VOLATILE PARALLEL UNSAFE; "
            "REVOKE ALL ON FUNCTION pg_temp.pgm_reuse_run(text,text[]), pg_temp.pgm_reuse_point(bigint), "
            "pg_temp.pgm_reuse_batch(bytea) FROM PUBLIC";
        checked(db.get(), PQexec(db.get(), prepare.c_str()), PGRES_COMMAND_OK);

        std::vector<std::string> parameters{fs::current_path().generic_string()};
        std::string query = "SELECT pg_temp.pgm_reuse_run($1, ARRAY[";
        for (int i = 1; i < argc; ++i) {
            std::string value(argv[i]);
            if (i > 1 && i % 2 == 0 && (parameters.back() == "--output-dir" || parameters.back() == "--metadata-model"
                    || parameters.back() == "--compare-metadata" || parameters.back() == "--rank-model"
                    || parameters.back() == "--basic-model" || parameters.back() == "--compare-rank"))
                value = fs::absolute(value).generic_string();
            parameters.push_back(value);
            if (i > 1) query += ",";
            query += "$" + std::to_string(i + 1);
        }
        query += "]::text[])";
        std::vector<const char*> values;
        for (const auto& value : parameters) values.push_back(value.c_str());
        checked(db.get(), PQexecParams(db.get(), query.c_str(), static_cast<int>(values.size()), nullptr,
                                       values.data(), nullptr, nullptr, 0), PGRES_TUPLES_OK);
        checked(db.get(), PQexec(db.get(), "ROLLBACK"), PGRES_COMMAND_OK);
    } catch (const std::exception& ex) {
        std::cerr << ex.what() << '\n';
        return 1;
    }
}
