#include "dataset.hpp"
#include "workload.hpp"
#include "strategies.hpp"
#include <iostream>
#include <fstream>
#include <array>
#include <numeric>
#include <chrono>
#include <random>
#include <algorithm>
using Clock = std::chrono::steady_clock;
static long long ns(Clock::time_point start){return std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now()-start).count();}
__declspec(noinline) uint64_t run(const SearchStrategy& strategy, const std::vector<Query>& q, size_t n) {
    uint64_t sum=0;
    for(size_t k=0;k<n;++k) sum+=strategy.seek_lower_bound(q[k].a);
    return sum;
}
struct Source {std::string name,path; bool center;};
constexpr size_t N=1000000;
constexpr size_t Q=4000000;
const Source sources[]={{"facebook","data/fb_200M_uint64",false},{"wikipedia","data/wiki_ts_200M_uint64",false},{"books","data/books_1M_uint64",true},{"osm_cellids","data/osm_cellids_1M_uint64",true}};
int main(int argc,char**argv){
    if(argc!=2)return 2;
    std::ofstream out(argv[1]);
    out.exceptions(std::ios::failbit | std::ios::badbit);
    out<<"dataset,rep,seed,slot,arm,bytes,height,segments,build_ns,seek_ns,queries,checksum\n";
    const char* labels[]={"binary","sparse","pgm64","sparse64k","stx"};
    std::mt19937_64 rng(56101);
    std::array<std::shared_ptr<Dataset>,4> datasets;
    std::array<size_t,4> sizes;
    for(int d=0;d<4;++d){
        auto& src=sources[d];
        auto& ds=datasets[d];
        ds=Dataset::load_sosd_binary(src.path,N,true,src.center);
        if(ds->size()!=N)return 3;
        PGMStrategy<64> idx(ds->keys.data(),N);
        sizes[d]=idx.index_size_bytes();
        for(size_t i=0,first=0;i<N;++i){
            if(i==0||ds->keys[i]!=ds->keys[i-1])first=i;
            if(idx.seek_lower_bound(ds->keys[i])!=first) return 4;
        }
    }
    std::array<int,4> datasets_order{0,1,2,3};
    std::array<int,5> rotation{0,1,2,3,4};
    std::shuffle(rotation.begin(),rotation.end(),rng);
    for(int rep=0;rep<10;++rep){
        auto seed=93201+2*rep;
        std::shuffle(datasets_order.begin(),datasets_order.end(),rng);
        auto order=rotation;
        std::rotate(order.begin(),order.begin()+rep/2,order.end());
        if(rep%2)std::reverse(order.begin(),order.end());
        for(auto d:datasets_order){
            auto& ds=*datasets[d];
            auto keys=ds.keys.data();
            const size_t slots=sizes[d]/8, stride=(N+slots-1)/slots;
            const auto qs=make_point_workload(ds,Q,seed);
            uint64_t checksum=0;
            for(int i=0;i<5;++i){
                auto arm=order[i];
                std::unique_ptr<SearchStrategy> idx;
                auto t=Clock::now();
                switch(arm){
                    case 0:idx=std::make_unique<BinarySearchStrategy>(keys,N); break;
                    case 1:idx=std::make_unique<SparseIndexStrategy>(keys,N,stride); break;
                    case 2:idx=std::make_unique<PGMStrategy<64>>(keys,N); break;
                    case 3:idx=std::make_unique<SparseIndexStrategy>(keys,N,123); break;
                    case 4:idx=std::make_unique<BTreeStrategy>(keys,N); break;
                }
                auto setup=ns(t);
                if(arm==1 && idx->index_size_bytes()>sizes[d]) return 6;
                volatile uint64_t warm=run(*idx,qs,16384);
                t=Clock::now();
                auto sum=run(*idx,qs,Q);
                auto seek=ns(t);
                if(i&&checksum!=sum)return 5;
                checksum=sum;
                out<<sources[d].name<<','<<rep<<','<<seed<<','<<i<<','<<labels[arm]<<','<<idx->index_size_bytes()<<','<<idx->tree_height()<<','<<idx->segment_count_level0()<<','<<setup<<','<<seek<<','<<Q<<','<<sum<<std::endl;
            }
        }
        std::cout<<"rep "<<rep<<" OK"<<std::endl;
    }
}
