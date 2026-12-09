ALTER TABLE hypermesh_devices ADD COLUMN required_certification_protocol varchar(32)
    CHECK (required_certification_protocol IS NULL OR required_certification_protocol = 'sustained-decode-v2');
