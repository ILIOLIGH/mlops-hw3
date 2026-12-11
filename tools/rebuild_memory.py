from nimbus.model import Embeddings, configuration
from nimbus.storage import connection


def main():
    model = Embeddings(configuration("baseline")["embedding_model"])
    with connection() as db:
        rows = db.execute("""
            SELECT workspace,tenant,owner,key,version,value FROM memory_facts WHERE NOT deleted
        """).fetchall()
    with connection(vector=True) as db:
        db.execute("""
            DELETE FROM memory_vectors v WHERE NOT EXISTS (
                SELECT 1 FROM memory_facts f WHERE (f.workspace,f.tenant,f.owner,f.key,f.version)
                =(v.workspace,v.tenant,v.owner,v.key,v.version) AND NOT f.deleted
            )
        """)
        count = 0
        for row in rows:
            scope = tuple(row[name] for name in ("workspace", "tenant", "owner", "key", "version"))
            vector = model.encode(f"{row['key']}: {row['value']}", "passage")
            count += db.execute("""
                INSERT INTO memory_vectors
                SELECT workspace,tenant,owner,key,version,%s FROM memory_facts
                WHERE (workspace,tenant,owner,key,version)=(%s,%s,%s,%s,%s) AND NOT deleted
                ON CONFLICT (workspace,tenant,owner,key,version) DO UPDATE SET embedding=excluded.embedding
            """, (vector, *scope)).rowcount
    print(f"Memory vectors rebuilt: {count}")


if __name__ == "__main__":
    main()
