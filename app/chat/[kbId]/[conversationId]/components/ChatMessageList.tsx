'use client';

import {
  CheckCircleOutlined,
  FileTextOutlined,
  LoadingOutlined,
  BulbOutlined,
  UserOutlined,
  AimOutlined,
  ReadOutlined,
  SearchOutlined,
  ArrowRightOutlined,
  BarChartOutlined,
} from '@ant-design/icons';
import { Avatar, Button, Progress, Space, Tag, Typography } from 'antd';
import { useEffect, useRef, useState } from 'react';
import type { Citation, Message } from '@/types';
import MarkdownMessage from '@/components/markdown-message';

interface ChatMessageListProps {
  messages: Message[];
  coach: boolean;
  onSuggest: (value: string) => void;
  onStats: () => void;
  userAvatar?: string;
  onCitationOpen?: (citation: Citation) => void;
  onRetry?: (message: Message) => void;
  retryDisabled?: boolean;
}

function formatTime(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' });
}

function confidenceColor(score: number) {
  if (score >= 0.8) return 'var(--color-score-high)';
  if (score >= 0.6) return 'var(--color-score-medium)';
  return 'var(--color-score-low)';
}

function confidenceLabel(score: number) {
  if (score >= 0.8) return '高置信';
  if (score >= 0.6) return '中置信';
  return '低置信';
}

function isQuestionsDoc(title: string) {
  return title.startsWith('题目:');
}

/** 单条引用卡片（展开显示详情） */
function CitationCard({
  citation,
  index,
  onOpen,
}: {
  citation: Citation;
  index: number;
  onOpen?: (c: Citation) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const isQuestion = isQuestionsDoc(citation.documentTitle);
  const score = Math.round(citation.confidenceScore * 100);

  return (
    <div className={`citation-chip ${expanded ? 'is-expanded' : ''}`}>
      <button
        type="button"
        aria-expanded={expanded}
        className="citation-chip__btn"
        onClick={() => setExpanded(!expanded)}
      >
        <Tag
          icon={isQuestion ? undefined : <FileTextOutlined />}
          color={isQuestion ? 'blue' : undefined}
          className="citation-chip__tag"
        >
          [{citation.index ?? index + 1}] {citation.documentTitle}
        </Tag>
        <Progress
          type="circle"
          percent={score}
          size={24}
          strokeColor={confidenceColor(citation.confidenceScore)}
          format={() => ''}
          className="citation-chip__score"
        />
      </button>
      {expanded && (
        <div className="citation-chip__detail">
          <div className="citation-chip__meta">
            <Space size={8}>
              <Tag color={isQuestion ? 'blue' : 'default'}>{isQuestion ? '题目' : '文档'}</Tag>
              <span style={{ color: confidenceColor(citation.confidenceScore), fontWeight: 600, fontSize: 12 }}>
                {confidenceLabel(citation.confidenceScore)} · {score}%
              </span>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                片段 #{citation.chunkIndex + 1}
              </Typography.Text>
            </Space>
          </div>
          {citation.preview && (
            <Typography.Paragraph
              type="secondary"
              ellipsis={{ rows: 3, expandable: true, symbol: '展开' }}
              className="citation-chip__preview"
            >
              {citation.preview}
            </Typography.Paragraph>
          )}
          <button type="button" className="citation-chip__link" onClick={() => onOpen?.(citation)}>
            打开知识库 →
          </button>
        </div>
      )}
    </div>
  );
}

export default function ChatMessageList({
  messages,
  coach,
  onSuggest,
  onStats,
  userAvatar,
  onCitationOpen,
  onRetry,
  retryDisabled,
}: ChatMessageListProps) {
  const list = useRef<HTMLDivElement>(null);
  const sticky = useRef(true);
  const last = messages.at(-1);
  useEffect(() => {
    const el = list.current;
    if (el && (sticky.current || last?.role === 'user')) el.scrollTop = el.scrollHeight;
  }, [last]);
  if (!messages.length) {
    const ideas = coach
      ? ([
          [
            <AimOutlined key="target" />,
            '找出薄弱点',
            '根据我的练习记录，找出反复失分的题目，结合知识库给出复习建议。',
          ],
          [<ReadOutlined key="book" />, '从题库考我', '从当前题库挑一道题考我，等我回答后再点评。'],
          [
            <SearchOutlined key="search" />,
            '梳理知识点',
            '请结合知识库资料，梳理重点知识和容易混淆的概念，标注资料来源。',
          ],
        ] as const)
      : ([
          [<ReadOutlined key="book" />, '概括资料', '根据知识库内容概括关键知识点，并标注资料来源。'],
          [<SearchOutlined key="search" />, '对比概念', '请根据资料，比较两个容易混淆的概念，举例说明区别。'],
        ] as const);
    return (
      <div className="coach-intro">
        <section>
          <svg className="coach-mark" viewBox="0 0 80 68" fill="none" aria-hidden="true">
            <path d="M9 19Q24 15 40 25Q56 15 71 19V57Q56 53 40 63Q24 53 9 57Z" fill="currentColor" opacity=".23" />
            <path
              d="M15 12Q29 12 40 21V56Q29 47 15 47ZM65 12Q51 12 40 21V56Q51 47 65 47Z"
              fill="var(--color-surface)"
              stroke="currentColor"
              strokeWidth="3"
              strokeLinejoin="round"
            />
            <path d="M23 25L32 28M23 33L32 36" stroke="currentColor" strokeWidth="3" strokeLinecap="round" />
            <path
              d="M61 0Q63 14 76 16Q63 18 61 32Q59 18 46 16Q59 14 61 0Z"
              stroke="var(--color-surface)"
              strokeWidth="3"
              fill="currentColor"
            />
          </svg>
          <h2>{coach ? '今天想练什么？' : '想查点什么？'}</h2>
          <p>{coach ? '从最近的错题开始，或让教练挑一道新题。' : '向当前知识库提问，回答后可以展开引用查看原文。'}</p>
          <div className="coach-ideas">
            {ideas.map(([icon, title, q]) => (
              <button
                key={title}
                title={q}
                type="button"
                onClick={() => {
                  onSuggest(q);
                  document.querySelector<HTMLTextAreaElement>('.composer textarea')?.focus();
                }}
              >
                {icon}
                {title}
                <ArrowRightOutlined />
              </button>
            ))}
          </div>
          {coach && (
            <button className="coach-stats" type="button" onClick={onStats}>
              <BarChartOutlined /> 查看我的练习记录
            </button>
          )}
        </section>
      </div>
    );
  }
  return (
    <div
      className="chat-msg-list"
      ref={list}
      onScroll={(e) => {
        const el = e.currentTarget;
        sticky.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
      }}
    >
      {messages.map((item) => {
        const isUser = item.role === 'user';
        return (
          <article className={`chat-msg ${isUser ? 'is-user' : 'is-ai'}`} key={item.id}>
            <Avatar
              className="chat-msg__avatar"
              src={isUser ? userAvatar : undefined}
              icon={isUser ? <UserOutlined /> : <BulbOutlined />}
            />
            <div className="chat-msg__body">
              {item.steps && item.steps.length > 0 && (
                <div role="status" className="coach-steps" aria-label="教练操作">
                  <Space size={[14, 4]} wrap>
                    {item.steps.map((step) => (
                      <Typography.Text key={step.id} type="secondary" className="chat-msg__role">
                        {step.status === 'completed' && <CheckCircleOutlined aria-label="已完成" />}
                        {step.status === 'running' && item.streaming && <LoadingOutlined aria-label="执行中" />}{' '}
                        {step.label}
                        {(step.status === 'failed' || (step.status === 'running' && !item.streaming)) && '（未完成）'}
                      </Typography.Text>
                    ))}
                  </Space>
                </div>
              )}
              <div className="chat-msg__bubble">
                {item.streaming && !item.content ? (
                  <span className="thinking-dots">
                    <i />
                    <i />
                    <i />
                  </span>
                ) : (
                  <MarkdownMessage>{item.content}</MarkdownMessage>
                )}
              </div>
              {item.error && (
                <div role="alert">
                  <Typography.Text type="danger">{item.error}</Typography.Text>
                  {item.retryQuestion && onRetry && (
                    <Button size="small" disabled={retryDisabled} onClick={() => onRetry(item)}>
                      重试此问题
                    </Button>
                  )}
                </div>
              )}
              <div className="chat-msg__meta">
                <Typography.Text type="secondary" className="chat-msg__time">
                  {formatTime(item.createdAt)}
                </Typography.Text>
                {isUser && (
                  <Typography.Text type="secondary" className="chat-msg__role">
                    你
                  </Typography.Text>
                )}
              </div>
              {!isUser && item.citations && item.citations.length > 0 && (
                <div className="chat-msg__citations">
                  <strong>参考资料</strong>
                  {item.citations.map((c, i) => (
                    <CitationCard
                      key={`${c.documentId}-${c.chunkIndex}-${i}`}
                      citation={c}
                      index={i}
                      onOpen={onCitationOpen}
                    />
                  ))}
                </div>
              )}
            </div>
          </article>
        );
      })}
    </div>
  );
}
