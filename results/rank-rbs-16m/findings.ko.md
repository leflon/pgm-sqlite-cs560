같은 키 100만 개에 대한 조회 수를 1,600만 회까지 늘렸다. **Facebook 4·8 KiB에서는 세 DB 모두 PGM의 평균 시간이 RBS보다 짧았다. 16 KiB 이상에서는 PGM이 들어가는 30개 조건 모두 RBS가 빨랐다.**

- **역전이 뚜렷한 경우**는 PostgreSQL의 Facebook 4 KiB였다. 100만 회에는 PGM이 평균 4.45% 느렸고 4번 모두 졌다. 400만 회부터 모든 측정점에서 4번 모두 이겼다. 1,600만 회에는 평균 3.98% 빨랐다.
- **반복 간 편차**도 컸다. 1,600만 회의 SQLite Facebook 4 KiB에서 PGM은 평균 4.99% 빨랐지만 4번 중 2번만 이겼다. DuckDB Books 4 KiB에서는 3번 이겼지만 평균은 0.94% 느렸다.
- **현재 estimator**는 1,600만 회에 DB별로 PGM을 8번 요청했다. 6번은 PGM을 쓰고 Wikipedia 4·8 KiB 두 건은 Binary로 돌아갔다. 두 건에서 RBS 고정보다 717~835 ms 더 썼다. 이 중 버린 PGM의 구축 시간은 25~39 ms였다. 손실 대부분은 이후 Binary로 조회한 데서 생겼다.
- **DuckDB**에서 현재 estimator가 RBS 고정보다 0.46% 빠른 이유는 OSM CellIDs에서 Sparse를 골라 1.24초를 절약했기 때문이다. PGM을 사용한 여섯 조건만 합치면 0.25초 더 걸렸다.
