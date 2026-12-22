from education.bootstrap import initialize

if __name__ == "__main__":
    db = initialize()
    print("数据库迁移与合成种子导入完成。")
    db.engine.dispose()
