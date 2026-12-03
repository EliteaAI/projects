#     Copyright 2026 EPAM Systems
#
#     Licensed under the Apache License, Version 2.0 (the "License");
#     you may not use this file except in compliance with the License.
#     You may obtain a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#     Unless required by applicable law or agreed to in writing, software
#     distributed under the License is distributed on an "AS IS" BASIS,
#     WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#     See the License for the specific language governing permissions and
#     limitations under the License.

from sqlalchemy import Column, Integer, String, DateTime

from tools import db, db_tools, rpc_tools, data_tools


class Statistic(db_tools.AbstractBaseMixin, db.Base, rpc_tools.RpcMixin):
    __tablename__ = "statistic"

    id = Column(Integer, primary_key=True)
    project_id = Column(Integer, unique=False, nullable=False)
    # start_time = Column(String(128), unique=False)
    start_time = Column(DateTime, server_default=data_tools.utcnow())
    vuh_used = Column(Integer, unique=False, default=0)
    performance_test_runs = Column(Integer, unique=False, default=0)
    sast_scans = Column(Integer, unique=False, default=0)
    dast_scans = Column(Integer, unique=False, default=0)
    public_pool_workers = Column(Integer, unique=False, default=0)
    ui_performance_test_runs = Column(Integer, unique=False, default=0)
    tasks_executions = Column(Integer, unique=False, default=0)
