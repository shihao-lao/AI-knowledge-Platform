'use client';

import { App, Select } from 'antd';
import {
  DeleteOutlined,
  PlusOutlined,
  BookOutlined,
  MessageOutlined,
  BarChartOutlined,
  ReadOutlined,
  FileTextOutlined,
  AudioOutlined,
  BulbOutlined,
  SearchOutlined,
} from '@ant-design/icons';
import { useEffect, useState } from 'react';
import { useParams, useRouter } from 'next/navigation';
import type { ChatMode, Message } from '@/types';
import { chatPath, knowledgePath, statisticsPath, questionsPath, resumesPath } from '@/lib/paths';
import HubShell from '@/components/hub-shell';
import { sendChatMessage } from '@/lib/chat-api';
import { api, type ApiKnowledge, type ApiConversation, type ApiUser } from '@/lib/api-client';
import ChatMessageList from './components/ChatMessageList';
import ChatInputArea from './components/ChatInputArea';
import InterviewPanel from './components/InterviewPanel';

import './coach.css';

const modes = [
  { id: 'coach', label: '复习教练', icon: <BulbOutlined /> },
  { id: 'question', label: '知识问答', icon: <SearchOutlined /> },
  { id: 'interview', label: '模拟面试', icon: <AudioOutlined /> },
] as const;

export default function ChatConversationPage() {
  const router = useRouter();
  const params = useParams();
  const kbIdParam = typeof params.kbId === 'string' ? params.kbId : undefined;
  const conversationIdParam = typeof params.conversationId === 'string' ? params.conversationId : undefined;

  const { message, modal } = App.useApp();

  const [knowledgeBases, setKnowledgeBases] = useState<ApiKnowledge[]>([]);
  const [conversations, setConversations] = useState<ApiConversation[]>([]);
  const [messages, setMessages] = useState<Message[]>([]);
  const [loading, setLoading] = useState(false);
  const [me, setMe] = useState<ApiUser | null>(null);

  const activeKbId =
    kbIdParam && knowledgeBases.some((kb) => kb.id === kbIdParam) ? kbIdParam : (knowledgeBases[0]?.id ?? '');
  const activeKb = knowledgeBases.find((item) => item.id === activeKbId) ?? knowledgeBases[0];
  const kbConversations = conversations.filter((c) => c.knowledgeId === activeKbId);
  const activeConversationId =
    conversationIdParam && kbConversations.some((chat) => chat.id === conversationIdParam)
      ? conversationIdParam
      : (kbConversations[0]?.id ?? '');
  const activeConversation = kbConversations.find((chat) => chat.id === activeConversationId);

  const [readyId, setReadyId] = useState('');
  const [historyError, setHistoryError] = useState(false);
  const [input, setInput] = useState('');
  const [sending, setSending] = useState(false);
  const [chatMode, setChatMode] = useState<ChatMode>('coach');

  useEffect(() => {
    let cancelled = false;
    setChatMode('coach');
    if (activeConversationId) {
      api
        .getInterview(activeConversationId)
        .then(({ data }) => {
          if (!cancelled && data) setChatMode('interview');
        })
        .catch(() => {
          /* 面试面板会展示请求错误，知识问答仍可使用 */
        });
    }
    return () => {
      cancelled = true;
    };
  }, [activeConversationId]);

  // 获取知识库列表
  const fetchKnowledgeBases = async () => {
    try {
      const result = await api.listKnowledge();
      setKnowledgeBases(result.data);
    } catch (error) {
      console.error('获取知识库列表失败:', error);
    }
  };

  // 获取对话列表
  const fetchConversations = async (knowledgeId: string) => {
    try {
      const result = await api.listConversations(knowledgeId);
      setConversations(result.data);
    } catch (error) {
      console.error('获取对话列表失败:', error);
    }
  };

  // 获取消息列表
  const fetchMessages = async (conversationId: string, cancelled: () => boolean) => {
    setReadyId('');
    setHistoryError(false);
    try {
      const result = await api.listMessages(conversationId);
      if (cancelled()) return;
      setMessages(
        result.data.map((m) => ({
          id: m.id,
          role: m.role as 'user' | 'assistant',
          content: m.content,
          citations: m.citations,
          createdAt: m.createdAt,
        })),
      );
    } catch (error) {
      if (!cancelled()) setHistoryError(true);
      console.error('获取消息失败:', error);
    } finally {
      if (!cancelled()) setReadyId(conversationId);
    }
  };

  useEffect(() => {
    fetchKnowledgeBases();
    api.me().then(setMe);
  }, []);

  useEffect(() => {
    if (activeKbId) {
      fetchConversations(activeKbId);
    }
  }, [activeKbId]);

  useEffect(() => {
    if (knowledgeBases.length === 0) return;
    if (kbIdParam && knowledgeBases.some((kb) => kb.id === kbIdParam)) return;
    if (knowledgeBases[0]) {
      router.replace(chatPath(knowledgeBases[0].id));
    }
  }, [kbIdParam, knowledgeBases, router]);

  useEffect(() => {
    let cancelled = false;
    if (activeConversationId) {
      fetchMessages(activeConversationId, () => cancelled);
      return () => {
        cancelled = true;
      };
    } else {
      setMessages([]);
    }
  }, [activeConversationId]);

  useEffect(() => {
    if (conversationIdParam && !conversations.some((chat) => chat.id === conversationIdParam)) {
      // 对话不存在，等待加载
      return;
    }
    if (!conversationIdParam && kbConversations[0]) {
      router.replace(chatPath(activeKbId, kbConversations[0].id));
    }
  }, [conversationIdParam, conversations, activeKbId, kbConversations, router]);

  const sendMessageToLLM = async (question: string) => {
    if (!activeConversationId || chatMode === 'interview') return;

    const userMessage: Message = {
      id: `msg_${Date.now()}_user`,
      role: 'user',
      content: question,
      createdAt: new Date().toISOString(),
    };
    setMessages((prev) => [...prev, userMessage]);

    const assistantId = `msg_${Date.now()}_assistant`;
    setMessages((prev) => [
      ...prev,
      {
        id: assistantId,
        role: 'assistant',
        content: '',
        citations: [],
        createdAt: new Date().toISOString(),
        streaming: true,
      },
    ]);

    await sendChatMessage(
      { conversationId: activeConversationId, question, enableSearch: true, mode: chatMode },
      {
        onStep: (step) => {
          setMessages((prev) =>
            prev.map((item) => {
              if (item.id !== assistantId) return item;
              const otherSteps = (item.steps ?? []).filter((s) => s.id !== step.id);
              return { ...item, steps: [...otherSteps, step] };
            }),
          );
        },
        onDelta: (content) => {
          setMessages((prev) =>
            prev.map((item) => (item.id === assistantId ? { ...item, content, streaming: true } : item)),
          );
        },
        onCompleted: (content, citations) => {
          setMessages((prev) =>
            prev.map((item) => (item.id === assistantId ? { ...item, content, citations, streaming: false } : item)),
          );
          // 服务端已更新标题/消息数，刷新会话列表
          fetchConversations(activeKbId);
        },
        onError: (error) => {
          message.error(typeof error === 'string' ? error : '发生未知错误');
          setMessages((prev) =>
            prev.map((item) =>
              item.id === assistantId ? { ...item, error, retryQuestion: question, streaming: false } : item,
            ),
          );
        },
      },
    );
  };

  const sendMessage = (draft = input) => {
    const question = draft.trim();
    if (!question || loading || sending) return;
    setInput('');
    setSending(true);
    sendMessageToLLM(question).finally(() => setSending(false));
  };

  const retryMessage = (failedMessage: Message) => {
    if (!failedMessage.retryQuestion || loading || sending) return;
    // Send a new turn, keeping the interrupted attempt visible for comparison.
    setSending(true);
    sendMessageToLLM(failedMessage.retryQuestion).finally(() => setSending(false));
  };

  const createNewConversation = async () => {
    if (!activeKbId) return;

    setLoading(true);
    try {
      const result = await api.createConversation(activeKbId, '新对话');
      const newConversation = result.data;

      // 刷新对话列表
      await fetchConversations(activeKbId);
      setMessages([]);

      router.push(chatPath(activeKbId, newConversation.id));
      message.success('已开始新对话');
    } catch (error) {
      console.error('创建对话失败:', error);
      message.error('创建对话失败');
    } finally {
      setLoading(false);
    }
  };

  const openConversation = (conversationId: string) => {
    router.push(chatPath(activeKbId, conversationId));
  };

  const deleteConversation = async (conversationId: string) => {
    try {
      await api.deleteConversation(conversationId);
      const remaining = conversations.filter((c) => c.id !== conversationId);
      setConversations(remaining);

      // 如果删除的是当前对话，跳转到另一个对话或创建新对话
      if (conversationId === activeConversationId) {
        if (remaining.length > 0) {
          const next = remaining.find((c) => c.knowledgeId === activeKbId) || remaining[0];
          router.push(chatPath(activeKbId, next.id));
        } else {
          createNewConversation();
        }
      }
      message.success('对话已删除');
    } catch (err) {
      console.error('删除对话失败:', err);
      message.error('删除对话失败');
    }
  };

  const goToKnowledge = () => {
    router.push(knowledgePath(activeKbId));
  };

  const goToStatistics = () => {
    router.push(statisticsPath(activeKbId));
  };

  return (
    <HubShell>
      <aside className="hub-sidebar coach-nav" id="app-sidebar">
        <div className="hub-brand">
          <span className="hub-brand__mark">知</span>
          <span>知识中枢</span>
        </div>

        <nav className="hub-nav">
          <button type="button" className="hub-nav__item" onClick={goToKnowledge}>
            <BookOutlined />
            <span>知识库</span>
          </button>
          <button type="button" className="hub-nav__item is-active">
            <MessageOutlined />
            <span>AI 对话</span>
          </button>
          <button type="button" className="hub-nav__item" onClick={goToStatistics}>
            <BarChartOutlined />
            <span>学习统计</span>
          </button>
          <button type="button" className="hub-nav__item" onClick={() => router.push(questionsPath(activeKbId))}>
            <ReadOutlined />
            <span>面试题库</span>
          </button>
          <button type="button" className="hub-nav__item" onClick={() => router.push(resumesPath())}>
            <FileTextOutlined />
            <span>简历分析</span>
          </button>
        </nav>

        <div className="hub-side-section">
          <div className="hub-section-title">
            <span>历史记录</span>
            <span>{kbConversations.length}</span>
          </div>
          {kbConversations.length ? (
            kbConversations.map((chat) => (
              <div key={chat.id} className={`hub-chat-record ${activeConversationId === chat.id ? 'is-active' : ''}`}>
                <button type="button" className="hub-chat-record__btn" onClick={() => openConversation(chat.id)}>
                  <MessageOutlined />
                  <span>
                    <strong>{chat.title}</strong>
                    <small>{chat.messageCount} 条消息 · 当前知识库</small>
                  </span>
                </button>
                <button
                  type="button"
                  aria-label={`删除对话 ${chat.title}`}
                  className="hub-chat-record__delete"
                  onClick={(e) => {
                    e.stopPropagation();
                    modal.confirm({
                      title: '确定删除此对话？',
                      content: '删除后不可恢复',
                      okText: '删除',
                      cancelText: '取消',
                      okButtonProps: { danger: true },
                      onOk: () => deleteConversation(chat.id),
                    });
                  }}
                >
                  <DeleteOutlined />
                </button>
              </div>
            ))
          ) : (
            <span className="hub-empty-hint">当前知识库暂无对话</span>
          )}
        </div>

        <div className="hub-sidebar__bottom">
          <button type="button" className="coach-create" onClick={createNewConversation} disabled={loading}>
            <PlusOutlined /> 新建对话
          </button>
        </div>
      </aside>

      <main className="hub-main">
        <section className="chat-workspace">
          <div className="chat-main">
            <header className="coach-header">
              <h1 title={activeConversation?.title}>{activeConversation?.title || 'AI 对话'}</h1>
              <div className="coach-modes" role="group" aria-label="对话模式">
                {modes.map((m) => (
                  <button
                    type="button"
                    key={m.id}
                    aria-pressed={chatMode === m.id}
                    disabled={sending || !activeConversationId}
                    onClick={() => setChatMode(m.id)}
                  >
                    {m.icon}
                    {m.label}
                  </button>
                ))}
              </div>
              <Select
                aria-label="当前知识库"
                value={activeKbId}
                onChange={(kbId) => {
                  router.push(chatPath(kbId));
                }}
                options={knowledgeBases.map((kb) => ({ value: kb.id, label: kb.name }))}
              />
            </header>
            {chatMode === 'interview' && activeConversationId ? (
              <InterviewPanel key={activeConversationId} conversationId={activeConversationId} />
            ) : (
              <>
                {!activeConversationId || readyId !== activeConversationId ? (
                  <div className="coach-loading" role="status">
                    正在加载对话…
                  </div>
                ) : historyError ? (
                  <div className="coach-loading" role="alert">
                    对话加载失败 <button onClick={() => window.location.reload()}>重新加载</button>
                  </div>
                ) : (
                  <ChatMessageList
                    coach={chatMode === 'coach'}
                    onSuggest={(q) => setInput(q)}
                    onStats={goToStatistics}
                    messages={messages}
                    userAvatar={me?.avatar}
                    onCitationOpen={goToKnowledge}
                    onRetry={retryMessage}
                    retryDisabled={loading || sending}
                  />
                )}
                <ChatInputArea
                  value={input}
                  onChange={setInput}
                  onSend={() => sendMessage()}
                  disabled={loading || !activeConversationId || readyId !== activeConversationId || historyError}
                  sending={sending}
                  coach={chatMode === 'coach'}
                />
              </>
            )}
          </div>
        </section>
      </main>
    </HubShell>
  );
}
