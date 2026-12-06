"""测试夹具：在导入应用前把示例数据库指向临时路径，避免污染运行期数据。"""
import os
import tempfile

_tmpdir = tempfile.mkdtemp(prefix="workbench-test-")
os.environ.setdefault("WORKBENCH_DB", os.path.join(_tmpdir, "test.sqlite3"))
