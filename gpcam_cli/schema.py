"""Database migrations as (version, SQL), copied from the Haskell version.

One fix: no migration ever creates timestamp_corrections, so Postgres migration 12
failed on a new database.  Here it only touches that table if it exists.
"""

SQLITE = [
    (1, """
        create table if not exists media (media_id primary key, camera_model,
        captured_at, created_at, file_size,
        moments_count, source_duration,
        media_type, width, height,
        ready_to_view, thumbnail)
    """),
    (1, """
        create table if not exists
        meta (media_id primary key, camera_model, captured_at,
        lat, lon, max_speed_2d, max_speed_3d, max_faces, main_scene, main_scene_prob)
    """),
    (1, "create table if not exists metablob (media_id primary key, meta blob, format text, backedup boolean)"),
    (1, """
        create table if not exists areas (area_id integer primary key autoincrement,
        name text,
        lat1 real, lon1 real,
        lat2 real, lon2 real)
    """),
    (1, "create table if not exists moments (media_id, moment_id integer, timestamp integer)"),
    (1, "create index if not exists moments_by_medium on moments(media_id)"),
    (2, "create table if not exists config (key, value)"),
    (2, "insert into config values ('bucket', '')"),
    (3, "create table if not exists notifications (id integer primary key autoincrement, type text, title text, message text)"),
    (4, "drop table if exists notifications"),
    (5, "alter table media add column variants blob"),
    (6, "create table if not exists uploads (filename, media_id, upid, did, partnum)"),
    (6, "create table if not exists upload_parts (media_id, part)"),
    (7, "alter table upload_parts add column partnum"),
    (8, "create table if not exists s3backup (media_id, filename, status, response)"),
    (9, "insert into config values ('s3copyfunc', 'download-to-s3')"),
    (9, "insert into config values ('s3copySQSQueue', '')"),
    (10, "create unique index if not exists s3backup_by_file on s3backup(filename)"),
    (11, "alter table metablob add column meta_length int"),
    (11, "update metablob set meta_length = length(meta)"),
    (12, "alter table uploads add column chunk_size int"),
    (12, "update uploads set chunk_size = 6291456"),
    (13, "alter table media add column raw_json blob"),
    (14, "alter table media add column filename text"),
    (14, "update media set filename = json_extract(raw_json, '$.filename')"),
    (15, "alter table meta add column max_distance real"),
    (15, "alter table meta add column total_distance real"),
    (17, "drop table if exists gps_readings"),
    (18, """
        create table if not exists gps_readings (
        media_id varchar not null,
        timestamp timestamptz not null,
        lat float8 not null,
        lon float8 not null,
        altitude float8 not null,
        speed2d float not null,
        speed3d float not null,
        dop float not null,
        fix int4 not null)
    """),
    (18, "create index gps_readings_by_media_id on gps_readings(media_id)"),
    (19, """
        create table if not exists files (
        media_id varchar not null,
        label text not null,
        type text not null,
        item_number int4 not null,
        file_size int8 not null
        )
    """),
    (19, "create index files_by_media_id on files(media_id)"),
    (20, "alter table files add column section not null"),
]

POSTGRES = [
    (1, """
        create table if not exists media (media_id varchar primary key not null,
        camera_model varchar,
        captured_at timestamptz, created_at timestamptz,
        file_size int8,
        moments_count int,
        source_duration varchar, -- numericish?
        media_type varchar, -- should be an enum
        width int, height int,
        ready_to_view varchar, -- should be enum
        thumbnail bytea,
        variants bytea, -- json,
        raw_json bytea, -- json,
        filename varchar
        )
    """),
    (1, """
        create table if not exists
        meta (media_id varchar primary key not null,
        camera_model varchar,
        captured_at timestamptz,
        lat float8, lon float8,
        max_speed_2d float8, max_speed_3d float8, max_faces int,
        main_scene varchar,
        main_scene_prob float4,
        max_distance float8,
        total_distance float8)
    """),
    (1, """
        create table if not exists
        metablob (media_id varchar primary key, meta bytea, meta_length int, format varchar, backedup boolean)
    """),
    (1, """
        create table if not exists areas (area_id serial primary key,
        name text,
        lat1 float8, lon1 float8,
        lat2 float8, lon2 float8)
    """),
    (1, "create table if not exists moments (media_id varchar, moment_id varchar, timestamp int)"),
    (1, "create index if not exists moments_by_medium on moments(media_id)"),
    (1, "create table if not exists config (key varchar, value varchar)"),
    (1, "insert into config values ('bucket', '')"),
    (1, "insert into config values ('s3copyfunc', 'download-to-s3')"),
    (1, "insert into config values ('s3copySQSQueue', '')"),
    (1, "create table if not exists uploads (filename varchar, media_id varchar, upid varchar, did varchar, partnum int, chunk_size int)"),
    (1, "create table if not exists upload_parts (media_id varchar, part int, partnum int)"),
    (1, "create table if not exists s3backup (media_id varchar, filename varchar, status varchar, response varchar)"),
    (1, "create unique index if not exists s3backup_by_file on s3backup(filename)"),
    (1, "create table if not exists authinfo (ts timestamptz, owner_id varchar, access_token varchar, refresh_token varchar, expires_in int)"),
    (2, """
        alter table meta add constraint fk_meta_mid FOREIGN KEY (media_id) REFERENCES media (media_id);
        alter table metablob add constraint fk_metablob_mid FOREIGN KEY (media_id) REFERENCES media (media_id);
        alter table moments add constraint fk_moments_mid FOREIGN KEY (media_id) REFERENCES media (media_id);
        create unique index uploads_pk on uploads (media_id, partnum);
        alter table upload_parts add constraint fk_upload_parts FOREIGN KEY (media_id, partnum) REFERENCES uploads (media_id, partnum);
        alter table s3backup add constraint fk_s3backup_mid FOREIGN KEY (media_id) REFERENCES media (media_id);
    """),
    (3, "alter table media alter column source_duration type interval using (source_duration || ' milliseconds')::interval"),
    (4, "alter table media alter column created_at set not null"),
    (4, "alter table media alter column captured_at set not null"),
    (4, "alter table media alter column file_size set not null"),
    (4, "alter table media alter column moments_count set not null"),
    (4, "alter table media alter column media_type set not null"),
    (4, "alter table metablob alter column format set not null"),
    (4, "alter table metablob alter column meta_length set not null"),
    (4, "update metablob set backedup = false where backedup is null"),
    (4, "alter table metablob alter column backedup set not null"),
    (4, "alter table uploads alter column filename set not null"),
    (4, "alter table uploads alter column media_id set not null"),
    (4, "alter table uploads alter column upid set not null"),
    (4, "alter table uploads alter column did set not null"),
    (4, "alter table uploads alter column partnum set not null"),
    (4, "alter table uploads alter column chunk_size set not null"),
    (4, "alter table upload_parts alter column media_id set not null"),
    (4, "alter table upload_parts alter column part set not null"),
    (4, "alter table upload_parts alter column partnum set not null"),
    (4, "alter table moments alter column media_id set not null"),
    (4, "alter table moments alter column moment_id set not null"),
    (5, "alter table metablob drop constraint fk_metablob_mid"),
    (7, "drop table if exists gps_readings"),
    (8, """
        create table if not exists gps_readings (
        media_id varchar not null,
        timestamp timestamptz not null,
        lat float8 not null,
        lon float8 not null,
        altitude float8 not null,
        speed2d float8 not null,
        speed3d float8 not null,
        dop float8 not null,
        fix int4 not null)
    """),
    (8, "create index gps_readings_by_media_id on gps_readings(media_id)"),
    (9, "alter table media alter column raw_json type jsonb using (encode(raw_json, 'escape'))::jsonb"),
    (9, "alter table media alter column variants type jsonb using (encode(variants, 'escape'))::jsonb"),
    (10, """
        create table if not exists files (
        media_id varchar not null,
        label text not null,
        type text not null,
        item_number int4 not null,
        file_size int8 not null
        )
    """),
    (10, "create index files_by_media_id on files(media_id)"),
    (11, "alter table files add column section text not null"),
    (12, """
        ALTER TABLE gps_readings ADD CONSTRAINT fk_gps_readings_mid
        FOREIGN KEY (media_id) REFERENCES media (media_id) ON DELETE CASCADE;
        ALTER TABLE files ADD CONSTRAINT fk_files_mid
        FOREIGN KEY (media_id) REFERENCES media (media_id) ON DELETE CASCADE;
        ALTER TABLE metablob ADD CONSTRAINT fk_metablob_mid
        FOREIGN KEY (media_id) REFERENCES media (media_id) ON DELETE CASCADE;
        ALTER TABLE upload_parts ALTER CONSTRAINT fk_upload_parts
        DEFERRABLE INITIALLY IMMEDIATE;
        ALTER TABLE meta DROP CONSTRAINT IF EXISTS fk_meta_mid;
        ALTER TABLE meta ADD CONSTRAINT fk_meta_mid
        FOREIGN KEY (media_id) REFERENCES media (media_id) ON DELETE CASCADE;
        ALTER TABLE moments DROP CONSTRAINT IF EXISTS fk_moments_mid;
        ALTER TABLE moments ADD CONSTRAINT fk_moments_mid
        FOREIGN KEY (media_id) REFERENCES media (media_id) ON DELETE CASCADE;
        ALTER TABLE s3backup DROP CONSTRAINT IF EXISTS fk_s3backup_mid;
        ALTER TABLE s3backup ADD CONSTRAINT fk_s3backup_mid
        FOREIGN KEY (media_id) REFERENCES media (media_id) ON DELETE CASCADE;
        ALTER TABLE IF EXISTS timestamp_corrections ADD CONSTRAINT fk_timestamp_corrections_mid
        FOREIGN KEY (media_id) REFERENCES media (media_id) ON DELETE CASCADE;
        ALTER TABLE upload_parts DROP CONSTRAINT IF EXISTS fk_upload_parts;
        ALTER TABLE upload_parts ADD CONSTRAINT fk_upload_parts
        FOREIGN KEY (media_id, partnum) REFERENCES uploads (media_id, partnum)
        ON DELETE CASCADE DEFERRABLE INITIALLY IMMEDIATE;
        CREATE INDEX IF NOT EXISTS upload_parts_media_partnum_idx ON upload_parts(media_id, partnum);
        CREATE INDEX IF NOT EXISTS uploads_media_id_idx ON uploads(media_id);
        DO $$ BEGIN
        IF to_regclass('timestamp_corrections') IS NOT NULL THEN
        CREATE INDEX IF NOT EXISTS timestamp_corrections_media_id_idx ON timestamp_corrections(media_id);
        END IF;
        END $$;
        ALTER TABLE uploads ADD CONSTRAINT fk_uploads_mid
        FOREIGN KEY (media_id) REFERENCES media (media_id) ON DELETE CASCADE;
        CREATE INDEX IF NOT EXISTS files_media_id_idx ON files(media_id);
        CREATE INDEX IF NOT EXISTS metablob_media_id_idx ON metablob(media_id);
        CREATE INDEX IF NOT EXISTS gps_readings_media_id_idx ON gps_readings(media_id);
        CREATE INDEX IF NOT EXISTS meta_media_id_idx ON meta(media_id);
        CREATE INDEX IF NOT EXISTS moments_media_id_idx ON moments(media_id);
        CREATE INDEX IF NOT EXISTS s3backup_media_id_idx ON s3backup(media_id);
    """),
    (13, """
        alter table uploads drop constraint fk_uploads_mid;
        alter table metablob drop constraint fk_metablob_mid;
    """),
]
