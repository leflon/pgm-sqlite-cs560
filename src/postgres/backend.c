#include "postgres.h"
#include "fmgr.h"
#include "funcapi.h"
#include "executor/spi.h"
#include "miscadmin.h"
#include "utils/array.h"
#include "utils/builtins.h"
#include "utils/memutils.h"
#include "catalog/pg_type_d.h"
#include "bridge.h"

PG_MODULE_MAGIC;
PGDLLEXPORT Datum pgm_reuse_point(PG_FUNCTION_ARGS);
PGDLLEXPORT Datum pgm_reuse_batch(PG_FUNCTION_ARGS);
PGDLLEXPORT Datum pgm_reuse_run(PG_FUNCTION_ARGS);
PG_FUNCTION_INFO_V1(pgm_reuse_point);
PG_FUNCTION_INFO_V1(pgm_reuse_batch);
PG_FUNCTION_INFO_V1(pgm_reuse_run);

/* A set-returning SQL function produces one bigint tuple per matching value. */
Datum pgm_reuse_point(PG_FUNCTION_ARGS) {
    FuncCallContext* ctx;
    if (SRF_IS_FIRSTCALL()) {
        const int64_t* values = NULL;
        size_t count = 0;
        ctx = SRF_FIRSTCALL_INIT();
        if (!pgm_lookup_values(PG_GETARG_INT64(0), &values, &count))
            elog(ERROR, "no active PostgreSQL index lookup session");
        ctx->user_fctx = (void*) values;
        ctx->max_calls = count;
    }
    ctx = SRF_PERCALL_SETUP();
    if (ctx->call_cntr < ctx->max_calls) {
        int64 value = ((const int64_t*) ctx->user_fctx)[ctx->call_cntr];
        SRF_RETURN_NEXT(ctx, Int64GetDatum(value));
    }
    SRF_RETURN_DONE(ctx);
}

Datum pgm_reuse_batch(PG_FUNCTION_ARGS) {
    bytea* probes = PG_GETARG_BYTEA_PP(0);
    const size_t bytes = VARSIZE_ANY_EXHDR(probes);
    ReturnSetInfo* rs = (ReturnSetInfo*) fcinfo->resultinfo;
    bool isnull = false;
    if (!bytes || bytes % sizeof(int64_t)) elog(ERROR, "invalid packed lookup keys");
    InitMaterializedSRF(fcinfo, MAT_SRF_USE_EXPECTED_DESC);
    for (size_t off = 0; off < bytes; off += sizeof(int64_t)) {
        int64_t key;
        const int64_t* values = NULL;
        size_t count = 0;
        memcpy(&key, VARDATA_ANY(probes) + off, sizeof(key));
        if (!pgm_lookup_values(key, &values, &count))
            elog(ERROR, "no active PostgreSQL batch session");
        for (size_t j = 0; j < count; ++j) {
            Datum value = Int64GetDatum(values[j]);
            tuplestore_putvalues(rs->setResult, rs->setDesc, &value, &isnull);
        }
    }
    PG_RETURN_NULL();
}

Datum pgm_reuse_run(PG_FUNCTION_ARGS) {
    ArrayType* args;
    Datum* items;
    bool* nulls;
    int count;
    char** argv;
    char error[PGM_ERROR_LEN] = {0};
    char* directory;
    if (!superuser())
        ereport(ERROR, (errcode(ERRCODE_INSUFFICIENT_PRIVILEGE),
                        errmsg("the local benchmark driver requires a PostgreSQL superuser")));
    directory = text_to_cstring(PG_GETARG_TEXT_PP(0));
    args = PG_GETARG_ARRAYTYPE_P(1);
    deconstruct_array(args, TEXTOID, -1, false, TYPALIGN_INT, &items, &nulls, &count);
    argv = palloc_array(char*, count + 1);
    argv[0] = "reuse_postgres";
    for (int i = 0; i < count; ++i) {
        if (nulls[i]) elog(ERROR, "NULL study argument");
        argv[i + 1] = TextDatumGetCString(items[i]);
    }
    if (!pgm_run_driver(count + 1, argv, directory, error))
        ereport(ERROR, (errmsg_internal("%s", error)));
    PG_RETURN_VOID();
}

static void copy_spi_error(MemoryContext caller, char* error) {
    ErrorData* data;
    MemoryContextSwitchTo(caller);
    data = CopyErrorData();
    strlcpy(error, data->message, PGM_ERROR_LEN);
    FlushErrorState();
    FreeErrorData(data);
}

void* pgm_spi_open(int batch, char* error) {
    MemoryContext caller = CurrentMemoryContext;
    volatile SPIPlanPtr plan = NULL;
    PG_TRY();
    {
        Oid arg_type = batch ? BYTEAOID : INT8OID;
        if (SPI_connect() != SPI_OK_CONNECT) elog(ERROR, "could not connect to SPI");
        plan = SPI_prepare(batch ? "SELECT val FROM pg_temp.pgm_reuse_batch($1) AS val" :
                                   "SELECT val FROM pg_temp.pgm_reuse_point($1) AS val", 1, &arg_type);
        if (plan == NULL) elog(ERROR, "could not prepare the PostgreSQL point lookup");
    }
    PG_CATCH();
    {
        copy_spi_error(caller, error);
    }
    PG_END_TRY();
    return (void*) plan;
}

int pgm_spi_read(void* plan, const void* rows, size_t count, size_t stride, int batch,
                 uint64_t* checksum, char* error) {
    MemoryContext caller = CurrentMemoryContext;
    PG_TRY();
    {
        uint64_t sum = 0;
        for (size_t i = 0; i < (batch ? 1 : count); ++i) {
            bytea* probes = NULL;
            Datum param;
            if (batch) {
                const size_t bytes = count * sizeof(int64_t);
                probes = palloc(VARHDRSZ + bytes);
                SET_VARSIZE(probes, VARHDRSZ + bytes);
                memcpy(VARDATA(probes), rows, bytes);
                param = PointerGetDatum(probes);
            } else {
                int64_t key;
                memcpy(&key, (const char*) rows + i * stride, sizeof(key));
                param = Int64GetDatum(key);
            }
            if (SPI_execute_plan((SPIPlanPtr) plan, &param, NULL, true, 0) != SPI_OK_SELECT)
                elog(ERROR, "PostgreSQL point lookup failed");
            for (uint64 j = 0; j < SPI_processed; ++j) {
                bool isnull;
                Datum value = SPI_getbinval(SPI_tuptable->vals[j], SPI_tuptable->tupdesc, 1, &isnull);
                if (isnull) elog(ERROR, "unexpected NULL point lookup result");
                sum += (uint64_t) DatumGetInt64(value) + 1;
            }
            SPI_freetuptable(SPI_tuptable);
            if (probes) pfree(probes);
        }
        *checksum = sum;
    }
    PG_CATCH();
    {
        copy_spi_error(caller, error);
    }
    PG_END_TRY();
    return !*error;
}

void pgm_spi_close(void) {
    SPI_finish();
}

const char* pgm_server_version(void) {
    return PG_VERSION;
}
