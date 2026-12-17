'use client';

import { ArrowUpOutlined } from '@ant-design/icons';
import { Button, Input, Typography } from 'antd';

interface ChatInputAreaProps {
  value: string;
  onChange: (value: string) => void;
  onSend: () => void;
  sending?: boolean;
  coach?: boolean;
  disabled: boolean;
}

export default function ChatInputArea({ value, onChange, onSend, sending, coach, disabled }: ChatInputAreaProps) {
  const canSend = value.trim().length > 0 && !sending && !disabled;

  return (
    <div className="composer-wrap">
      <div className="composer">
        <Input.TextArea
          aria-label="输入消息"
          value={value}
          onChange={(event) => onChange(event.target.value)}
          maxLength={2000}
          autoSize={{ minRows: 2, maxRows: 6 }}
          placeholder={coach ? '描述你想复习的内容，或让我帮你出一道题…' : '向当前知识库提问'}
          disabled={disabled}
          onPressEnter={(event) => {
            if (!event.shiftKey && !event.nativeEvent.isComposing && event.keyCode !== 229) {
              event.preventDefault();
              if (canSend) onSend();
            }
          }}
        />
        <Button
          aria-label="发送消息"
          type="primary"
          shape="circle"
          className="composer__send"
          icon={<ArrowUpOutlined />}
          disabled={!canSend}
          loading={sending}
          onClick={onSend}
        />
      </div>
      <Typography.Text type="secondary" className="composer__hint">
        <span>{coach ? '结合练习记录与知识库' : '从当前知识库查找资料'}</span>
        <span>
          <span className="coach-keys">Enter 发送 · Shift + Enter 换行　</span>
          {value.length} / 2000
        </span>
      </Typography.Text>
    </div>
  );
}
