document.addEventListener('alpine:init', () => {
    Alpine.store('payment', {
        // ─── State ────────────────────────────────────────────────
        isProcessing: false,
        showVirtualAccount: false,

        copiedAccount: false,
        copiedAmount: false,

        timerSeconds: 0,
        timerInterval: null,
        formattedTimer: '',

        paymentEventSource: null,

        showPaymentError: false,
        paymentStatusMessage: '',

        verifyingPayment: false,
        paymentStatus: '',

        showSuccessModal: false,
        showExpiredModal: false,

        virtualAccountData: {
            account_number: '',
            account_name: '',
            bank_name: '',
            amount: 0,
            expires_at: '',
        },

        // ─── Internals ────────────────────────────────────────────
        _currentSessionId: null,
        _receiptUrl: null,
        _onReceiptClick: null,
        _onExpired: null,
        _onMismatch: null,
        _onClose: null,

        // ─── Public entry point ───────────────────────────────────
        async start(sessionId, service_mode, options = {}) {
            this.reset();

            this._currentSessionId = sessionId;
            this._onReceiptClick = options.onReceiptClick || null;
            this._onExpired      = options.onExpired      || null;
            this._onMismatch     = options.onMismatch     || null;
            this._onClose        = options.onClose        || null;

            this.isProcessing = true;

            try {
                const response = await axios.post('/payments/api/create-payment-session/', {
                    session_id: sessionId,
                    payment_method: 'transfer',
                    service_mode: service_mode,
                });

                const data = response.data;
                this.isProcessing = false;

                // Already paid → navigate straight to receipt
                if (data.redirect_to_receipt) {
                    this._receiptUrl = data.receipt_url || `/orders/${sessionId}/receipt/`;
                    this.goToReceipt();
                    return;
                }

                if (!data.success) {
                    throw new Error(data.error || 'Failed to generate account');
                }

                this._receiptUrl = data.receipt_url || `/orders/${sessionId}/receipt/`;

                this.virtualAccountData = {
                    account_number: data.account_number,
                    account_name:   data.account_name || 'FORK & CO.',
                    bank_name:      data.bank_name    || 'GTBank',
                    amount:         data.final_amount,
                    expires_at:     data.expires_at   || '1800',
                };

                this.timerSeconds = data.expires_in_seconds || 1800;
                this.updateTimerDisplay();
                this.showVirtualAccount = true;

                this._startTimer();
                this.startPaymentSSE(sessionId);

            } catch (error) {
                this.isProcessing = false;
                throw error;
            }
        },

        // ─── Timer == Tick every second ────────────────────────────────────────────────
        _startTimer() {
            if (this.timerInterval) clearInterval(this.timerInterval);

            this.timerInterval = setInterval(() => {
                if (this.timerSeconds > 0) {
                    this.timerSeconds--;
                    this.updateTimerDisplay();

                } else {
                    // 🛑 TIMER REACHED ZERO
                    clearInterval(this.timerInterval);
                    this.timerInterval = null;
                    this.formattedTimer = 'EXPIRED';

                    // Close the modal immediately
                    this.showVirtualAccount = false;
                    this.verifyingPayment = false;

                    // Stop listening for webhooks/SSE (account is dead anyway)
                    this.closePaymentSSE();

                    // Show custom modal instead of alert
                    // this.showExpiredModal = true;
                }
            }, 1000);
        },

        updateTimerDisplay() {
            const mins = Math.floor(this.timerSeconds / 60);
            const secs = this.timerSeconds % 60;
            this.formattedTimer = `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
        },

        // ─── Clipboard ────────────────────────────────────────────
        copyAccount() {
            navigator.clipboard.writeText(this.virtualAccountData.account_number).then(() => {
                this.copiedAccount = true;
                setTimeout(() => this.copiedAccount = false, 2000);
            });
        },

        copyAmount() {
            navigator.clipboard.writeText(String(this.virtualAccountData.amount)).then(() => {
                this.copiedAmount = true;
                setTimeout(() => this.copiedAmount = false, 2000);
            });
        },

        // ─── Terminal handlers ────────────────────────────────────
        _handleSuccess(data = {}) {
            this.closePaymentSSE();
            if (this.timerInterval) { clearInterval(this.timerInterval); this.timerInterval = null; }

            this.paymentStatus = 'success';
            this.verifyingPayment = false;
            this.showVirtualAccount = false;
            this.showSuccessModal = true;
        },

        _handleExpired(data = {}) {
            this.closePaymentSSE();
            if (this.timerInterval) { clearInterval(this.timerInterval); this.timerInterval = null; }

            this.verifyingPayment = false;
            this.showVirtualAccount = false;
            this.showExpiredModal = true;

            if (this._onExpired) this._onExpired(data);
        },

        _handleMismatch(data = {}) {
            this.verifyingPayment = false;
            this.showPaymentError = true;
            this.paymentStatusMessage =
                data.message ||
                'We received the wrong amount. A refund has been processed. Please transfer the exact total.';

            if (this._onMismatch) this._onMismatch(data);
        },

        // ─── Receipt navigation ───────────────────────────────────
        goToReceipt() {
            if (this._onReceiptClick) {
                this._onReceiptClick(this._receiptUrl);
            } else {
                window.location.reload();
            }
        },

        // ─── Requery ──────────────────────────────────────────────
        async verifyPayment() {
            this.verifyingPayment = true;
            const maxRetries = 3;
            const sessionId = this._currentSessionId;

            for (let attempt = 1; attempt <= maxRetries; attempt++) {
                try {
                    const response = await axios.post('/payments/api/requery-status/', {
                        session_id: sessionId,
                    });

                    const data = response.data;

                    if (data.status === 'success')  { this._handleSuccess(data);  return; }
                    if (data.status === 'mismatch') { this._handleMismatch(data); return; }
                    if (data.status === 'expired')  { this._handleExpired(data);  return; }

                    console.log('Re-query returned pending. Waiting on SSE...');
                    return;

                } catch (error) {
                    console.error(`Re-query attempt ${attempt} failed:`, error);

                    if (error.response?.status === 500 && attempt < maxRetries) {
                        const waitTime = 1000 * attempt;
                        console.warn(`Server error (500). Retrying in ${waitTime / 1000}s... (Attempt ${attempt}/${maxRetries})`);
                        await new Promise(resolve => setTimeout(resolve, waitTime));
                        continue;
                    }

                    console.error('Re-query failed completely or non-500 error. Falling back to SSE.');
                    return;
                }
            }
        },

        // ─── SSE ──────────────────────────────────────────────────
        startPaymentSSE(sessionId) {
            if (this.paymentEventSource) {
                this.paymentEventSource.close();
                this.paymentEventSource = null;
            }

            this.showPaymentError = false;
            this.paymentStatusMessage = '';

            const url = `/payments/sse/status/${sessionId}/`;
            console.log('🔌 Opening Payment SSE...', url);

            this.paymentEventSource = new EventSource(url);

            this.paymentEventSource.onmessage = (event) => {
                try {
                    const data = JSON.parse(event.data);
                    console.log('📨 Payment SSE Event:', data);

                    if (data.status === 'success')  { this._handleSuccess(data);  return; }
                    if (data.status === 'mismatch') { this._handleMismatch(data); return; }
                    if (data.status === 'expired')  { this._handleExpired(data);  return; }

                    console.warn('Unhandled SSE event:', data);
                } catch (e) {
                    console.error('SSE parse error:', e);
                }
            };

            this.paymentEventSource.onerror = () => {
                console.warn('⚠️ Payment SSE connection error.');
                this.closePaymentSSE();
            };
        },

        closePaymentSSE() {
            if (this.paymentEventSource) {
                this.paymentEventSource.close();
                this.paymentEventSource = null;
            }
        },

        // ─── User actions, close the VA UI(X) icon ─────────────────────────────────────────
        close() {
            this.closePaymentSSE();
            if (this.timerInterval) { clearInterval(this.timerInterval); this.timerInterval = null; }
            this.showVirtualAccount = false;
            if (this._onClose) this._onClose();
        },

        // ─── Reset ────────────────────────────────────────────────
        reset() {
            this.closePaymentSSE();
            if (this.timerInterval) { clearInterval(this.timerInterval); this.timerInterval = null; }

            this.isProcessing = false;
            this.showVirtualAccount = false;
            this.copiedAccount = false;
            this.copiedAmount = false;
            this.timerSeconds = 0;
            this.formattedTimer = '';
            this.showPaymentError = false;
            this.paymentStatusMessage = '';
            this.verifyingPayment = false;
            this.paymentStatus = '';
            this.showSuccessModal = false;
            this.showExpiredModal = false;
            this.virtualAccountData = {
                account_number: '',
                account_name: '',
                bank_name: '',
                amount: 0,
                expires_at: '',
            };

            this._currentSessionId = null;
            this._receiptUrl = null;
            this._onReceiptClick = null;
            this._onExpired = null;
            this._onMismatch = null;
            this._onClose = null;
        },
    });
});