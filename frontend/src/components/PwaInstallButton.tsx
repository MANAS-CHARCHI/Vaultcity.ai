import React, { useState } from 'react';
import { Download, X } from 'lucide-react';
import { usePwa } from '../pwa/usePwa';

interface PwaInstallButtonProps {
  variant?: 'floating' | 'nav' | 'inline';
  className?: string;
}

export const PwaInstallButton: React.FC<PwaInstallButtonProps> = ({
  variant = 'floating',
  className = '',
}) => {
  const { isInstallable, isInstalled, installApp } = usePwa();
  const [isDismissed, setIsDismissed] = useState(false);

  // Show only when browser supports direct 1-click native PWA download/install
  if (isInstalled || !isInstallable || (variant === 'floating' && isDismissed)) {
    return null;
  }

  const handleInstallClick = async () => {
    await installApp();
  };

  if (variant === 'floating') {
    return (
      <div
        className={`fixed bottom-20 md:bottom-6 right-3 sm:right-6 z-40 flex items-center shadow-lg rounded-full bg-stone-900/90 dark:bg-[#1E1611]/95 text-white backdrop-blur-md border border-orange-500/30 p-1 sm:p-1.5 transition-all hover:scale-[1.02] active:scale-[0.98] ${className}`}
      >
        <button
          type="button"
          onClick={handleInstallClick}
          title="Download & Install Vault City App"
          className="flex items-center space-x-2 pl-1.5 pr-2.5 py-1 text-xs font-mono font-medium cursor-pointer focus:outline-none"
        >
          <span className="flex items-center justify-center w-6 h-6 rounded-full bg-orange-600 text-white shrink-0 shadow-sm animate-pulse">
            <Download className="w-3.5 h-3.5" />
          </span>
          <span className="font-semibold text-white tracking-tight">
            Download PWA
          </span>
        </button>

        <button
          type="button"
          onClick={() => setIsDismissed(true)}
          title="Dismiss"
          className="p-1 rounded-full text-stone-400 hover:text-white hover:bg-stone-800 dark:hover:bg-stone-700/50 transition-colors cursor-pointer mr-0.5"
        >
          <X className="w-3 h-3" />
        </button>
      </div>
    );
  }

  return (
    <button
      type="button"
      onClick={handleInstallClick}
      title="Download & Install Vault City App"
      className={`p-1.5 rounded-md bg-orange-50/60 dark:bg-[#1C1510] border border-orange-200/60 dark:border-[#2D2118] text-orange-600 dark:text-orange-400 hover:text-orange-700 dark:hover:text-orange-300 transition-all cursor-pointer font-mono flex items-center justify-center ${className}`}
    >
      <Download className="w-3.5 h-3.5" />
    </button>
  );
};
