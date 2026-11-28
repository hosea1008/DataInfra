docker rm -f postgres16 2>/dev/null

docker run -d \
    --name postgres16 \
    -e POSTGRES_PASSWORD=postgres \
    -e POSTGRES_USER=postgres \
    -p 5432:5432 \
    -v /data5T/hsli/DataInfraDB:/var/lib/postgresql \
    --restart=unless-stopped \
    postgres:18.6

docker rm -f postgres16_testenv 2>/dev/null

docker run -d \
    --name postgres16_testenv \
    -e POSTGRES_PASSWORD=postgres \
    -e POSTGRES_USER=postgres \
    -p 5433:5432 \
    -v /data5T/hsli/DataInfraDBTest:/var/lib/postgresql \
    --restart=unless-stopped \
    postgres:18.6