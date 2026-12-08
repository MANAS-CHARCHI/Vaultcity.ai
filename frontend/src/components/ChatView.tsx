import React, { useState, useRef, useEffect } from "react";
import {
  FileText,
  Download,
  Maximize2,
  Loader2,
  SearchX,
  FileSearch,
} from "lucide-react";
import { ChatMessage, MatchedChatFile } from "../types";
import { apiDownloadFile, apiFetch } from "../services/api";

interface ChatViewProps {
  messages: ChatMessage[];
  onSendMessage: (query: string) => void;
  isLoading: boolean;
  onOpenDocument?: (idOrFilename: string) => void;
  onSearchInVault?: (query: string) => void;
}

const InlineChatFileViewer: React.FC<{
  file: MatchedChatFile;
  onExpand?: (idOrFilename: string) => void;
}> = ({ file, onExpand }) => {
  const [blobUrl, setBlobUrl] = useState<string | null>(null);
  const [textPreview, setTextPreview] = useState<string | null>(null);
  const [loading, setLoading] = useState<boolean>(true);
  const [failed, setFailed] = useState<boolean>(false);

  const mime = (file.mime_type || "").toLowerCase();
  const isImage = mime.startsWith("image/");
  const isPdf = mime === "application/pdf";
  const isText =
    mime.startsWith("text/") ||
    mime === "application/json" ||
    /\.(txt|md|csv|json)$/i.test(file.filename || "");

  useEffect(() => {
    let active = true;
    let objectUrl: string | null = null;
    setLoading(true);
    setFailed(false);
    setBlobUrl(null);
    setTextPreview(null);

    const loadContent = async () => {
      try {
        const res = await apiFetch(`/files/${file.id}/content`);
        if (!res.ok) {
          if (active) setFailed(true);
          return;
        }
        const blob = await res.blob();
        if (!active) return;

        if (isText) {
          const contentText = await blob.text();
          if (active) setTextPreview(contentText);
        } else {
          objectUrl = URL.createObjectURL(blob);
          setBlobUrl(objectUrl);
        }
      } catch {
        if (active) setFailed(true);
      } finally {
        if (active) setLoading(false);
      }
    };

    loadContent();

    return () => {
      active = false;
      if (objectUrl) {
        URL.revokeObjectURL(objectUrl);
      }
    };
  }, [file.id, isText]);

  const handleDownload = async () => {
    try {
      await apiDownloadFile(file.id, file.filename);
    } catch {
      // Handled gracefully
    }
  };

  return (
    <div className="space-y-2.5">
      {/* Compact File Header */}
      <div className="flex items-center justify-between gap-2 pb-2 border-b border-orange-100/70 dark:border-[#261B13]">
        <div className="flex items-center gap-2 min-w-0">
          <FileText className="w-3.5 h-3.5 text-orange-500 shrink-0" />
          <span className="text-xs font-semibold text-stone-900 dark:text-white truncate">
            {file.filename}
          </span>
          {typeof file.similarity === "number" && (
            <span className="text-[10px] font-mono font-bold bg-emerald-500/10 text-emerald-700 dark:text-emerald-400 border border-emerald-500/20 px-1.5 py-0.5 rounded shrink-0">
              {file.similarity.toFixed(1)}%
            </span>
          )}
        </div>

        <div className="flex items-center gap-1 shrink-0">
          {onExpand && (
            <button
              type="button"
              onClick={() => onExpand(file.id)}
              title="Open full preview"
              className="p-1.5 rounded-md text-stone-500 hover:text-orange-600 dark:text-stone-400 dark:hover:text-orange-300 hover:bg-orange-50 dark:hover:bg-[#251A12] transition-colors cursor-pointer"
            >
              <Maximize2 className="w-3.5 h-3.5" />
            </button>
          )}
          <button
            type="button"
            onClick={handleDownload}
            title="Download file"
            className="p-1.5 rounded-md text-stone-500 hover:text-orange-600 dark:text-stone-400 dark:hover:text-orange-300 hover:bg-orange-50 dark:hover:bg-[#251A12] transition-colors cursor-pointer"
          >
            <Download className="w-3.5 h-3.5" />
          </button>
        </div>
      </div>

      {/* Inline Open File Body */}
      {loading ? (
        <div className="flex items-center justify-center gap-2 py-10 rounded-xl bg-[#FFFCF9] dark:bg-[#140E0A] border border-orange-200/60 dark:border-[#382A20] text-xs font-mono text-stone-500 dark:text-stone-400">
          <Loader2 className="w-4 h-4 animate-spin text-orange-500" />
          <span>Opening {file.filename}...</span>
        </div>
      ) : failed ? (
        <div className="py-6 px-4 rounded-xl bg-[#FFFCF9] dark:bg-[#140E0A] border border-orange-200/60 dark:border-[#382A20] text-center space-y-2">
          <p className="text-xs font-mono text-stone-600 dark:text-stone-300">
            Could not preview {file.filename} inline.
          </p>
          <button
            type="button"
            onClick={handleDownload}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-mono font-semibold bg-orange-600 hover:bg-orange-700 text-white transition-colors cursor-pointer"
          >
            <Download className="w-3.5 h-3.5" />
            <span>Download File</span>
          </button>
        </div>
      ) : isImage && blobUrl ? (
        <div className="rounded-xl overflow-hidden border border-orange-200/60 dark:border-[#382A20] bg-[#FFFCF9] dark:bg-[#140E0A] p-1 flex items-center justify-center">
          <img
            src={blobUrl}
            alt={file.filename}
            className="w-full max-h-[420px] object-contain rounded-lg"
          />
        </div>
      ) : isPdf && blobUrl ? (
        <div className="rounded-xl overflow-hidden border border-orange-200/60 dark:border-[#382A20] bg-[#FFFCF9] dark:bg-[#140E0A]">
          <iframe
            src={blobUrl}
            title={file.filename}
            className="w-full h-[420px] rounded-lg border-0 bg-white"
          />
        </div>
      ) : isText && textPreview !== null ? (
        <pre className="p-3 rounded-xl border border-orange-200/60 dark:border-[#382A20] bg-[#FFFCF9] dark:bg-[#140E0A] text-[11px] font-mono text-stone-800 dark:text-stone-200 whitespace-pre-wrap max-h-[360px] overflow-y-auto">
          {textPreview}
        </pre>
      ) : (
        <div className="py-6 px-4 rounded-xl bg-[#FFFCF9] dark:bg-[#140E0A] border border-orange-200/60 dark:border-[#382A20] text-center space-y-2">
          <FileText className="w-6 h-6 mx-auto text-orange-500" />
          <p className="text-xs font-mono font-semibold text-stone-900 dark:text-stone-100">
            {file.document_type || file.mime_type}
          </p>
          <button
            type="button"
            onClick={handleDownload}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-mono font-semibold bg-orange-600 hover:bg-orange-700 text-white transition-colors cursor-pointer"
          >
            <Download className="w-3.5 h-3.5" />
            <span>Download {file.filename}</span>
          </button>
        </div>
      )}
    </div>
  );
};

export const ChatView: React.FC<ChatViewProps> = ({
  messages,
  onSendMessage,
  isLoading,
  onOpenDocument,
  onSearchInVault,
}) => {
  const [input, setInput] = useState("");
  const messagesContainerRef = useRef<HTMLDivElement>(null);

  const quickPrompts = [
    { label: "PAN Card", query: "PAN card" },
    { label: "Aadhaar Card", query: "Aadhaar card" },
    { label: "Resume / CV", query: "resume" },
    { label: "Salary Slip", query: "salary slip" },
  ];

  useEffect(() => {
    if (messages.length <= 1 && !isLoading) {
      if (messagesContainerRef.current) {
        messagesContainerRef.current.scrollTop = 0;
      }
      return;
    }
    const el = messagesContainerRef.current;
    if (el) {
      el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
    }
  }, [messages, isLoading]);

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    if (!input.trim() || isLoading) return;
    onSendMessage(input.trim());
    setInput("");
  };

  return (
    <div className="w-full max-w-2xl mx-auto flex flex-col flex-1 min-h-[calc(100dvh-7rem-env(safe-area-inset-top,0px)-env(safe-area-inset-bottom,0px))] md:min-h-[460px] md:h-[calc(100vh-160px)] md:max-h-[620px] bg-[#FFFCF9] md:bg-white dark:bg-[#140E0A] md:dark:bg-[#1C1510] border-0 md:border border-orange-200/80 dark:border-[#2D2118] rounded-none md:rounded-2xl shadow-none md:shadow-val overflow-hidden transition-all relative">
      {/* Clean Desktop Top Bar */}
      <div className="hidden md:flex shrink-0 px-4 py-2.5 border-b border-orange-200/60 dark:border-[#2D2118] items-center justify-between bg-orange-50/60 dark:bg-[#221913]">
        <div className="flex items-center space-x-2">
          <div className="w-4 h-4 rounded bg-orange-600 flex items-center justify-center text-white text-[9px] font-bold">
            vc
          </div>
          <span className="text-xs font-bold text-stone-900 dark:text-white font-sans">
            vault file search
          </span>
        </div>
      </div>

      {/* Message Stream */}
      <div
        ref={messagesContainerRef}
        className="flex-1 min-h-0 overflow-y-auto px-3.5 py-4 pb-20 md:pb-4 space-y-3.5"
      >
        {/* Welcome Screen when no messages */}
        {messages.length === 0 && (
          <div className="h-full flex flex-col items-center justify-center text-center px-4 py-8 pb-24 md:pb-8">
            <div className="w-11 h-11 rounded-2xl bg-orange-500/10 border border-orange-500/20 flex items-center justify-center text-orange-600 dark:text-orange-400 mb-3 shadow-xs">
              <FileSearch className="w-5 h-5 stroke-[1.75]" />
            </div>
            <h3 className="text-sm font-bold text-stone-900 dark:text-white mb-1 font-sans">
              Search Your Vault Files
            </h3>
            <p className="text-xs text-stone-500 dark:text-stone-400 max-w-sm mb-5 leading-relaxed">
              Uses pgvector similarity (&gt;80%) to open the single best matching file directly in chat:
            </p>

            <div className="flex flex-wrap justify-center gap-2 max-w-md">
              {quickPrompts.map((p, idx) => (
                <button
                  key={idx}
                  onClick={() => onSendMessage(p.query)}
                  className="px-3 py-1.5 rounded-lg bg-white dark:bg-[#1C1510] hover:bg-orange-50 dark:hover:bg-[#251A12] border border-orange-200/80 dark:border-[#2D2118] text-xs font-medium text-stone-800 dark:text-stone-200 transition-all cursor-pointer shadow-2xs active:scale-95"
                >
                  {p.label}
                </button>
              ))}
            </div>
          </div>
        )}

        {/* Messages */}
        {messages.map((msg, msgIdx) => {
          if (msg.sender === "user") {
            return (
              <div key={msg.id} className="flex justify-end">
                <div className="max-w-[85%] sm:max-w-[78%] rounded-2xl px-3.5 py-2 bg-orange-600 dark:bg-orange-500 text-white dark:text-stone-950 shadow-xs rounded-tr-xs">
                  <p className="text-xs sm:text-[13px] font-medium leading-relaxed whitespace-pre-wrap">
                    {msg.text}
                  </p>
                </div>
              </div>
            );
          }

          const matchedFile: MatchedChatFile | null =
            msg.matchedFile ||
            (Array.isArray(msg.sources) &&
            msg.sources[0] &&
            typeof msg.sources[0] === "object" &&
            msg.sources[0].id
              ? (msg.sources[0] as MatchedChatFile)
              : null);

          const cleanText = (msg.text || "").trim();
          const lowText = cleanText.toLowerCase();
          const isNotFound =
            !matchedFile &&
            (!cleanText ||
              lowText.startsWith("no result found") ||
              lowText === "no data found" ||
              cleanText.includes("Not found in verified document embeddings"));

          const prevUserMsg = [...messages.slice(0, msgIdx)]
            .reverse()
            .find((m) => m.sender === "user");

          return (
            <div key={msg.id} className="flex justify-start w-full">
              <div className="w-full sm:max-w-[92%] rounded-2xl p-3.5 sm:p-4 bg-white dark:bg-[#1C1510] border border-orange-200/80 dark:border-[#2D2118] shadow-xs rounded-tl-xs">
                {matchedFile ? (
                  <InlineChatFileViewer
                    file={matchedFile}
                    onExpand={onOpenDocument}
                  />
                ) : isNotFound ? (
                  <div className="flex flex-wrap items-center justify-between gap-2 py-0.5">
                    <div className="flex items-center gap-2 text-xs text-stone-600 dark:text-stone-300 font-medium font-mono">
                      <SearchX className="w-3.5 h-3.5 text-stone-400 shrink-0" />
                      <span>No result found. Search in Vault manually.</span>
                    </div>
                    {onSearchInVault && (
                      <button
                        type="button"
                        onClick={() => onSearchInVault(prevUserMsg?.text || "")}
                        className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-lg text-[11px] font-mono font-semibold bg-orange-500/10 hover:bg-orange-600 hover:text-white text-orange-700 dark:text-orange-400 dark:hover:bg-orange-500 dark:hover:text-stone-950 border border-orange-500/25 transition-colors cursor-pointer shrink-0"
                      >
                        <FileSearch className="w-3 h-3" />
                        <span>Search in Vault</span>
                      </button>
                    )}
                  </div>
                ) : (
                  <div className="text-xs sm:text-[13px] text-stone-900 dark:text-stone-100 leading-relaxed whitespace-pre-wrap">
                    {cleanText}
                  </div>
                )}
              </div>
            </div>
          );
        })}

        {/* Loading Indicator */}
        {isLoading && (
          <div className="flex items-center space-x-2 text-xs text-stone-600 dark:text-stone-400 bg-white dark:bg-[#1C1510] px-3.5 py-2 rounded-xl border border-orange-200/80 dark:border-[#2D2118] w-fit shadow-xs font-mono">
            <span className="flex space-x-1">
              <span
                className="w-1.5 h-1.5 rounded-full bg-orange-500 animate-bounce"
                style={{ animationDelay: "0ms" }}
              />
              <span
                className="w-1.5 h-1.5 rounded-full bg-orange-500 animate-bounce"
                style={{ animationDelay: "150ms" }}
              />
              <span
                className="w-1.5 h-1.5 rounded-full bg-orange-500 animate-bounce"
                style={{ animationDelay: "300ms" }}
              />
            </span>
            <span className="text-[11px] font-medium text-stone-500 dark:text-stone-400">
              finding matching file...
            </span>
          </div>
        )}
      </div>

      {/* Input Bar: Fixed at bottom right above mobile bottom nav on mobile; static on desktop */}
      <div className="fixed md:static bottom-[calc(3.5rem+env(safe-area-inset-bottom,0px))] md:bottom-auto left-0 right-0 z-30 md:z-auto shrink-0 bg-[#FFFCF9]/95 md:bg-white dark:bg-[#140E0A]/95 md:dark:bg-[#1C1510] backdrop-blur-md border-t border-orange-200/80 dark:border-[#2D2118] p-2.5 shadow-sm">
        <form
          onSubmit={handleSubmit}
          className="relative flex items-center max-w-2xl mx-auto w-full px-1 md:px-0"
        >
          <input
            type="text"
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder="Search your vault files..."
            className="w-full bg-white dark:bg-[#1C1510] border border-orange-200/90 dark:border-[#382A20] rounded-xl pl-3.5 pr-20 py-2.5 md:py-2 text-[14px] md:text-xs text-stone-900 dark:text-white placeholder-stone-400 focus:outline-none focus:border-orange-500 focus:ring-1 focus:ring-orange-500/20 shadow-xs transition-all font-sans"
          />
          <button
            type="submit"
            disabled={!input.trim() || isLoading}
            className="absolute right-2.5 md:right-1.5 top-1/2 -translate-y-1/2 px-3 py-1.5 md:py-1 bg-orange-600 hover:bg-orange-700 text-white dark:bg-orange-500 dark:hover:bg-orange-400 dark:text-stone-950 disabled:opacity-30 rounded-lg text-xs font-mono font-semibold transition-all hover:opacity-90 cursor-pointer flex items-center space-x-1 shrink-0 shadow-xs"
          >
            <span>{isLoading ? "Searching..." : "Find"}</span>
          </button>
        </form>
      </div>
    </div>
  );
};
