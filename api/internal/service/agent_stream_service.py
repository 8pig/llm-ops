
import json
import logging
from dataclasses import dataclass
from typing import Any, Generator
from uuid import UUID

from injector import inject

from internal.core.agent.agents.agent_queue_manager import AgentQueueManager
from internal.core.agent.entities.queue_entity import AgentThought, QueueEvent
from internal.entity.conversation_entity import InvokeFrom, MessageStatus
from internal.model import App, Message
from pkg.db import SQLAlchemy
from .base_service import BaseService
from .conversation_service import ConversationService

# 稀疏序列化时输出的字段(空值省略)
_SPARSE_FIELDS = (
    "thought", "observation", "tool", "tool_input",
    "latency", "total_token_count", "total_price",
)

# compat 模式下输出的字段(开放API对外契约，字段一个不少)
_COMPAT_FIELDS = (
    "thought", "observation", "tool", "tool_input", "answer",
    "latency", "total_token_count", "total_price",
)


def _frame(thought: AgentThought, extra: dict[str, Any], compat: bool, with_ids: bool = True) -> str:
    """将智能体事件转换成SSE帧文本

    说明：
    - event/id 每帧必带，前端依赖 id 定位同一条流式消息
    - with_ids 为 False 时省略 task_id/conversation_id/message_id，
      这三个字段前端仅在首帧初始化时读取，可显著缩减单帧体积
    - ping帧始终携带全部id，作为客户端兜底初始化的机会
    - 非compat模式省略空值字段以缩减帧体积
    - thought对agent_message/agent_reasoning事件必须始终输出，
      因为前端HomeView/IndexView使用 answer += data?.thought 累加，缺少该字段会渲染出undefined
    - 非compat模式不再输出answer，因为控制台三处前端均未使用该字段
    """
    # 1.组装必选字段
    payload: dict[str, Any] = {
        "event": thought.event.value,
        "id": str(thought.id),
    }
    if with_ids:
        payload["task_id"] = str(thought.task_id)
        payload.update(extra)

    # 2.ping事件仅保留id信息
    if thought.event == QueueEvent.PING:
        return f"event: ping\ndata:{json.dumps(payload, ensure_ascii=False)}\n\n"

    # 3.按模式输出其余字段
    for key in (_COMPAT_FIELDS if compat else _SPARSE_FIELDS):
        value = getattr(thought, key)
        if compat or value not in ("", None, {}, 0, 0.0):
            payload[key] = value

    # 4.保证流式累加所需字段存在
    if thought.event in (QueueEvent.AGENT_MESSAGE, QueueEvent.AGENT_REASONING):
        payload.setdefault("thought", "")

    # 5.非compat模式剔除answer,避免与thought重复传输同一份token
    if not compat and thought.event == QueueEvent.AGENT_MESSAGE:
        payload.pop("answer", None)

    return f"event: {thought.event.value}\ndata:{json.dumps(payload, ensure_ascii=False)}\n\n"


@inject
@dataclass
class AgentStreamService(BaseService):
    """智能体流式输出服务，统一处理事件出帧、断连兜底以及推理过程落库"""
    db: SQLAlchemy
    conversation_service: ConversationService

    def stream_agent(
            self,
            agent: Any,
            agent_state: dict[str, Any],
            extra: dict[str, Any],
            app: App,
            app_config: dict[str, Any],
            conversation_id: UUID,
            message_id: UUID,
            account_id: UUID,
            invoke_from: InvokeFrom,
            task_id: UUID,
            compat: bool = False,
    ) -> Generator[str, None, None]:
        """流式输出智能体事件，并保证任何结束路径上都完成落库

        说明：
        - 正常结束(STOP/ERROR/TIMEOUT/AGENT_END)按事件本身的状态落库
        - 客户端断连时生成器被close，finally中兜底落库并把消息标记为stop
        - 断连时同步写入停止标志，避免智能体子线程继续消耗token
        """
        # 1.定义推理过程字典以及结束标志
        agent_thoughts: dict[str, AgentThought] = {}
        finished = False
        header_sent = False

        try:
            # 2.循环消费智能体事件并逐帧输出
            for agent_thought in agent.stream(agent_state):
                # 3.ping事件无需参与持久化
                if agent_thought.event != QueueEvent.PING:
                    if agent_thought.event in (QueueEvent.AGENT_MESSAGE, QueueEvent.AGENT_REASONING):
                        self._accumulate(agent_thoughts, agent_thought)
                    else:
                        agent_thoughts[str(agent_thought.id)] = agent_thought
                        if agent_thought.event in (
                                QueueEvent.AGENT_END,
                                QueueEvent.STOP,
                                QueueEvent.ERROR,
                                QueueEvent.TIMEOUT,
                        ):
                            finished = True

                # 4.输出当前事件对应的SSE帧，id类字段仅在首帧与ping帧输出
                with_ids = (not header_sent) or agent_thought.event == QueueEvent.PING
                if with_ids and agent_thought.event != QueueEvent.PING:
                    header_sent = True
                yield _frame(agent_thought, extra, compat, with_ids)
        finally:
            # 5.未正常结束时判定为客户端断连，先写入停止标志让子线程退出
            if not finished:
                try:
                    AgentQueueManager.set_stop_flag(task_id, invoke_from, account_id)
                except Exception:
                    logging.exception("写入智能体停止标志失败, task_id: %s", task_id)

            # 6.无论成功失败均落库，避免断连丢失已生成内容
            try:
                self.conversation_service.save_agent_thoughts(
                    account_id=account_id,
                    app_id=app.id,
                    app_config=app_config,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    agent_thoughts=list(agent_thoughts.values()),
                )
                if not finished:
                    self.update(self.get(Message, message_id), status=MessageStatus.STOP)
            except Exception:
                logging.exception("流式会话收尾落库失败, message_id: %s", message_id)

    @classmethod
    def _accumulate(cls, agent_thoughts: dict[str, AgentThought], agent_thought: AgentThought) -> None:
        """叠加同一id下的流式消息内容"""
        event_id = str(agent_thought.id)

        # 1.首次出现直接记录
        if event_id not in agent_thoughts:
            agent_thoughts[event_id] = agent_thought
            return

        # 2.已存在则叠加推理内容与答案内容
        origin = agent_thoughts[event_id]
        agent_thoughts[event_id] = origin.model_copy(update={
            "thought": origin.thought + agent_thought.thought,
            "answer": origin.answer + agent_thought.answer,
            "latency": agent_thought.latency,
        })
