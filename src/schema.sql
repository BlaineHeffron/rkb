PRAGMA foreign_keys=ON;
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
BEGIN IMMEDIATE;
CREATE TABLE project(slug TEXT PRIMARY KEY, title TEXT NOT NULL);
CREATE TABLE record(
  id INTEGER PRIMARY KEY, uid TEXT NOT NULL UNIQUE DEFAULT (lower(hex(randomblob(16)))),
  project TEXT NOT NULL REFERENCES project, kind TEXT NOT NULL,
  origin TEXT NOT NULL CHECK(origin IN ('local','zotero','nodus')),
  external TEXT, head INTEGER NOT NULL DEFAULT 1 CHECK(head>=1),
  UNIQUE(project,origin,kind,external),
  CHECK ((origin='local')=(external IS NULL)),
  FOREIGN KEY(id,head) REFERENCES revision(id,n) DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE revision(
  id INTEGER NOT NULL REFERENCES record, n INTEGER NOT NULL CHECK(n>=1),
  title TEXT NOT NULL, text TEXT NOT NULL, body TEXT NOT NULL CHECK(json_type(body)='object'),
  created TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
  PRIMARY KEY(id,n)
);
CREATE TABLE edge(
  src INTEGER NOT NULL, sn INTEGER NOT NULL, rel TEXT NOT NULL CHECK(length(rel)>0),
  dst INTEGER NOT NULL, dn INTEGER NOT NULL, detail TEXT NOT NULL DEFAULT '{}' CHECK(json_type(detail)='object'),
  PRIMARY KEY(src,sn,rel,dst,dn,detail),
  FOREIGN KEY(src,sn) REFERENCES revision(id,n), FOREIGN KEY(dst,dn) REFERENCES revision(id,n),
  CHECK(src!=dst OR sn!=dn)
) WITHOUT ROWID;
CREATE INDEX incoming ON edge(dst,dn,rel);
CREATE INDEX by_project ON record(project,kind);
CREATE TABLE document(
 digest TEXT PRIMARY KEY CHECK(length(digest)=64 AND digest NOT GLOB '*[^0-9a-f]*'),
 size INTEGER NOT NULL CHECK(size>=0)
);
CREATE TABLE attachment(id INTEGER PRIMARY KEY REFERENCES record,digest TEXT NOT NULL REFERENCES document);
CREATE TABLE receipt(request TEXT PRIMARY KEY, payload TEXT NOT NULL, id INTEGER NOT NULL,n INTEGER NOT NULL,
 FOREIGN KEY(id,n) REFERENCES revision(id,n));
CREATE TABLE imported(project TEXT PRIMARY KEY REFERENCES project, fingerprint TEXT NOT NULL);
CREATE VIRTUAL TABLE search USING fts5(title,text,tokenize='unicode61 remove_diacritics 2');
CREATE VIEW current AS SELECT r.*,v.title,v.text,v.body,v.created FROM record r JOIN revision v ON r.id=v.id AND r.head=v.n;
CREATE TRIGGER index_insert AFTER INSERT ON revision BEGIN
 INSERT OR REPLACE INTO search(rowid,title,text) VALUES(new.id,new.title,new.text);
END;
CREATE TRIGGER sequential BEFORE INSERT ON revision BEGIN
 SELECT CASE WHEN new.n!=(SELECT head FROM record WHERE id=new.id) OR new.n!=1+coalesce((SELECT max(n) FROM revision WHERE id=new.id),0)
 THEN raise(ABORT,'revision sequence') END;
END;
CREATE TRIGGER strict_head BEFORE UPDATE ON record WHEN
 old.origin!='local' OR new.head!=old.head+1 OR new.uid!=old.uid OR new.kind!=old.kind OR new.project!=old.project OR new.id!=old.id OR new.origin!=old.origin
 BEGIN SELECT raise(ABORT,'immutable identity'); END;
CREATE TRIGGER same_project BEFORE INSERT ON edge WHEN
 (SELECT project FROM record WHERE id=new.src)!=(SELECT project FROM record WHERE id=new.dst)
 BEGIN SELECT raise(ABORT,'cross-project link'); END;
CREATE TRIGGER rev_no_edit BEFORE UPDATE ON revision BEGIN SELECT raise(ABORT,'immutable revision'); END;
CREATE TRIGGER rev_no_delete BEFORE DELETE ON revision BEGIN SELECT raise(ABORT,'immutable revision'); END;
CREATE TRIGGER edge_no_edit BEFORE UPDATE ON edge BEGIN SELECT raise(ABORT,'immutable link'); END;
CREATE TRIGGER edge_no_delete BEFORE DELETE ON edge BEGIN SELECT raise(ABORT,'immutable link'); END;
PRAGMA application_id=1380663857;
PRAGMA user_version=1;
COMMIT;
