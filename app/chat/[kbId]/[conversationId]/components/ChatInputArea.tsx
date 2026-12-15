'use client';

import { SendOutlined } from '@ant-design/icons';
import { Button, Input, Typography } from 'antd';

interface ChatInputAreaProps {
  value: string;
  onChange: (value: string) => void;
  onSend: () => void;
  sending?: boolean;
  coach?: boolean;
}

export default function ChatInputArea({ value, onChange, onSend, sending, coach }: ChatInputAreaProps) {
  const canSend = value.trim().length > 0 && !sending;

  return (
    <div className="composer-wrap">
      <div className="composer">
        <Input.TextArea
          value={value}
          onChange={(event) => onChange(event.target.value)}
          maxLength={2000}
          autoSize={{ minRows: 1, maxRows: 6 }}
          placeholder={coach ? '根据最近的练习找出我的薄弱点，再从题库选一道题考我' : '向当前知识库提问'}
          disabled={sending}
          onPressEnter={(event) => {
            if (!event.shiftKey) {
              event.preventDefault();
              if (canSend) onSend();
            }
          }}
        />
        <Button
          type="primary"
          shape="circle"
          className="composer__send"
          icon={<SendOutlined />}
          disabled={!canSend}
          loading={sending}
          onClick={onSend}
        />
      </div>
      <Typography.Text type="secondary" className="composer__hint">
        Enter 发送 · Shift+Enter 换行 · {value.length}/2000
      </Typography.Text>
    </div>
  );
}
