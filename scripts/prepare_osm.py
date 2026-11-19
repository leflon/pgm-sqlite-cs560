#!/usr/bin/env python3
"""
Parses a Geofabrik .osm.pbf extract (using pure Python + zlib + numpy)
and writes:
  1. data/osm_dc_nodes.bin:
     Header: uint64_t num_nodes
     Body:   num_nodes records of (int64_t node_id, double lat, double lon),
             sorted ascending by node_id (unique).
  2. data/osm_dc_routes.bin:
     Header: uint64_t num_routes, uint64_t nodes_per_route
     Body:   real clustered/route-ordered node_ids extracted from OSM ways.
"""

import os
import struct
import sys
import zlib
import numpy as np


def read_varint(buf, pos):
    result = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7


def decode_zigzag(n):
    return (n >> 1) ^ -(n & 1)


def iter_pbf_fields(buf, start=0, end=None):
    if end is None:
        end = len(buf)
    pos = start
    while pos < end:
        tag, pos = read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = read_varint(buf, pos)
            yield field_num, wire_type, val
        elif wire_type == 2:
            length, pos = read_varint(buf, pos)
            yield field_num, wire_type, (pos, pos + length)
            pos += length
        elif wire_type == 1:
            yield field_num, wire_type, buf[pos:pos + 8]
            pos += 8
        elif wire_type == 5:
            yield field_num, wire_type, buf[pos:pos + 4]
            pos += 4
        else:
            raise ValueError(f"Unsupported wire type {wire_type}")


def unpack_packed_sint64(buf, start, end):
    out = []
    pos = start
    acc = 0
    while pos < end:
        v, pos = read_varint(buf, pos)
        acc += decode_zigzag(v)
        out.append(acc)
    return out


def parse_dense_nodes(buf, start, end, granularity, lat_offset, lon_offset):
    ids = []
    lats = []
    lons = []
    for fnum, wtype, val in iter_pbf_fields(buf, start, end):
        if wtype == 2 and fnum == 1:
            ids = unpack_packed_sint64(buf, val[0], val[1])
        elif wtype == 2 and fnum == 8:
            lats = unpack_packed_sint64(buf, val[0], val[1])
        elif wtype == 2 and fnum == 9:
            lons = unpack_packed_sint64(buf, val[0], val[1])
    if not ids:
        return None
    ids_arr = np.array(ids, dtype=np.int64)
    lats_arr = 1e-9 * (lat_offset + granularity * np.array(lats, dtype=np.float64))
    lons_arr = 1e-9 * (lon_offset + granularity * np.array(lons, dtype=np.float64))
    return ids_arr, lats_arr, lons_arr


def parse_way_refs(buf, start, end):
    for fnum, wtype, val in iter_pbf_fields(buf, start, end):
        if wtype == 2 and fnum == 8:  # refs (delta-coded node IDs)
            return unpack_packed_sint64(buf, val[0], val[1])
    return None


def parse_primitive_block(blob_data):
    granularity = 100
    lat_offset = 0
    lon_offset = 0
    groups = []
    for fnum, wtype, val in iter_pbf_fields(blob_data):
        if fnum == 2 and wtype == 2:
            groups.append(val)
        elif fnum == 17 and wtype == 0:
            granularity = val
        elif fnum == 19 and wtype == 0:
            lat_offset = decode_zigzag(val)
        elif fnum == 20 and wtype == 0:
            lon_offset = decode_zigzag(val)

    node_batches = []
    way_batches = []
    for g_start, g_end in groups:
        for fnum, wtype, val in iter_pbf_fields(blob_data, g_start, g_end):
            if fnum == 2 and wtype == 2:  # DenseNodes
                parsed = parse_dense_nodes(
                    blob_data, val[0], val[1], granularity, lat_offset, lon_offset
                )
                if parsed is not None:
                    node_batches.append(parsed)
            elif fnum == 3 and wtype == 2:  # Way
                refs = parse_way_refs(blob_data, val[0], val[1])
                if refs and len(refs) >= 2:
                    way_batches.append(refs)
    return node_batches, way_batches


def main():
    pbf_path = sys.argv[1] if len(sys.argv) > 1 else "data/district-of-columbia-latest.osm.pbf"
    out_nodes_path = "data/osm_dc_nodes.bin"
    out_routes_path = "data/osm_dc_routes.bin"

    print(f"Parsing OSM PBF file: {pbf_path} ...")
    all_ids = []
    all_lats = []
    all_lons = []
    all_ways = []

    with open(pbf_path, "rb") as f:
        data = f.read()

    pos = 0
    n_len = len(data)
    while pos < n_len:
        header_len = struct.unpack(">I", data[pos:pos + 4])[0]
        pos += 4
        blob_type = ""
        datasize = 0
        for fnum, wtype, val in iter_pbf_fields(data, pos, pos + header_len):
            if fnum == 1 and wtype == 2:
                blob_type = data[val[0]:val[1]].decode("utf-8", errors="ignore")
            elif fnum == 3 and wtype == 0:
                datasize = val
        pos += header_len

        raw_blob = None
        for fnum, wtype, val in iter_pbf_fields(data, pos, pos + datasize):
            if fnum == 1 and wtype == 2:
                raw_blob = data[val[0]:val[1]]
            elif fnum == 3 and wtype == 2:
                raw_blob = zlib.decompress(data[val[0]:val[1]])
        pos += datasize

        if blob_type == "OSMData" and raw_blob is not None:
            nbatches, wbatches = parse_primitive_block(raw_blob)
            for ids_a, lats_a, lons_a in nbatches:
                all_ids.append(ids_a)
                all_lats.append(lats_a)
                all_lons.append(lons_a)
            all_ways.extend(wbatches)

    ids = np.concatenate(all_ids)
    lats = np.concatenate(all_lats)
    lons = np.concatenate(all_lons)

    # Sort and deduplicate by node_id
    order = np.argsort(ids, kind="mergesort")
    ids = ids[order]
    lats = lats[order]
    lons = lons[order]

    unique_mask = np.empty(len(ids), dtype=bool)
    unique_mask[0] = True
    unique_mask[1:] = ids[1:] != ids[:-1]
    ids = ids[unique_mask]
    lats = lats[unique_mask]
    lons = lons[unique_mask]

    print(f"Extracted {len(ids):,} unique OSM nodes and {len(all_ways):,} OSM ways.")
    print(f"Node ID range: [{ids[0]}, {ids[-1]}]")

    # Write interleaved binary struct: uint64 count, then N * (int64 id, float64 lat, float64 lon)
    rec_dtype = np.dtype([("node_id", "<i8"), ("lat", "<f8"), ("lon", "<f8")])
    records = np.empty(len(ids), dtype=rec_dtype)
    records["node_id"] = ids
    records["lat"] = lats
    records["lon"] = lons

    with open(out_nodes_path, "wb") as f:
        f.write(struct.pack("<Q", len(records)))
        records.tofile(f)
    print(f"Wrote {out_nodes_path} ({os.path.getsize(out_nodes_path):,} bytes)")

    # Build simulated routes from real OSM ways:
    # Chain contiguous ways into 20 routes of 5,000 node lookups each (100,000 total route node lookups),
    # verifying every node_id exists in the nodes table.
    id_set_check_idx = np.searchsorted(ids, np.concatenate(all_ways))
    all_way_nodes = np.concatenate(all_ways)
    valid_mask = (id_set_check_idx < len(ids)) & (ids[np.minimum(id_set_check_idx, len(ids) - 1)] == all_way_nodes)
    valid_way_nodes = all_way_nodes[valid_mask]

    num_routes = 20
    nodes_per_route = 5000
    total_needed = num_routes * nodes_per_route
    rng = np.random.default_rng(42)
    route_nodes = np.empty(total_needed, dtype=np.int64)
    # Pick 20 random starting offsets in the sequential way stream so each route traverses
    # 5,000 spatially/way-clustered real OSM node references
    for r in range(num_routes):
        start_idx = int(rng.integers(0, max(1, len(valid_way_nodes) - nodes_per_route)))
        route_nodes[r * nodes_per_route:(r + 1) * nodes_per_route] = valid_way_nodes[
            start_idx:start_idx + nodes_per_route
        ]

    with open(out_routes_path, "wb") as f:
        f.write(struct.pack("<QQ", num_routes, nodes_per_route))
        route_nodes.tofile(f)
    print(f"Wrote {out_routes_path}: {num_routes} routes x {nodes_per_route} way-clustered node lookups")


if __name__ == "__main__":
    main()
