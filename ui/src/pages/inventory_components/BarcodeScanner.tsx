import React, { useCallback, useContext, useState } from 'react';
import { Button, Card, Modal, ModalClose, ModalDialog, Stack, Typography, Alert } from '@mui/joy';

import { ErrorReporting } from '../..';
import CLIENT from '../../client';
import Html5QrcodePlugin from '../components/Html5QrCodePlugin';
import SlotIdSelect from '../components/SlotIdSelect';

interface BarcodeScannerProps {
  open: boolean;
  onClose: () => void;
  onItemAdded: () => void;
}

const BarcodeScanner: React.FC<BarcodeScannerProps> = ({ open, onClose, onItemAdded }) => {
  const [scannedBarcode, setScannedBarcode] = useState<string>('');
  const [slotIds, setSlotIds] = useState<Set<number>>(new Set());

  const [isSubmitting, setIsSubmitting] = useState(false);

  const [showScanner, setShowScanner] = useState(false);

  const setErr = useContext(ErrorReporting);

  const handleScanSuccess = useCallback((decodedText: string) => {
    setScannedBarcode(decodedText);
    setShowScanner(false);
  }, []);

  const handleScanError = useCallback((error: string) => {
    // Ignore scanning errors - they're normal during scanning
    console.debug('QR code scan error:', error);
  }, []);

  const handleSubmit = async () => {
    if (!scannedBarcode.trim()) {
      setErr('Please scan a barcode first');
      return;
    }

    if (slotIds.size === 0) {
      setErr('Please enter at least one slot ID');
      return;
    }

    setIsSubmitting(true);

    try {
      // Convert Set<number> to string array for API
      const slotIdList = Array.from(slotIds).map(id => id.toString(16).toUpperCase());

      await CLIENT.addItemByBarcodeAndAssignSlotsApiIphoneItemPost({
        addItemByBarcodeRequestIPhone: {
          slotIds: slotIdList,
          barcode: scannedBarcode,
        },
      });

      // Reset form and close
      setScannedBarcode('');
      setSlotIds(new Set());
      onItemAdded();
      onClose();
    } catch (err) {
      setErr('Failed to add item to inventory. Please try again. ' + err);
    } finally {
      setIsSubmitting(false);
    }
  };

  const handleClose = () => {
    setShowScanner(false);
    setScannedBarcode('');
    setSlotIds(new Set());
    onClose();
  };

  return (
    <Modal open={open} onClose={handleClose}>
      <ModalDialog sx={{ maxWidth: '600px', width: '90vw' }}>
        <ModalClose />
        <Typography level="h3" sx={{ mb: 2 }}>
          Scan Barcode & Add to Inventory
        </Typography>

        <Alert color="primary" sx={{ mb: 2 }}>
          <Typography level="body-sm">
            This tool allows you to quickly scan DigiKey product bags and add them to your inventory.
            Scan the barcode on the product bag, then specify which storage slots to assign the items to.
          </Typography>
        </Alert>

        <Stack spacing={2} sx={{
          overflow: 'auto',
        }}>
          {/* Scanner Controls */}
          <Card variant="outlined">
            <Typography level="title-sm" sx={{ mb: 1 }}>
              Scanner
            </Typography>
            <Stack direction="row" spacing={1} sx={{ mb: 2 }}>
              <Button
                onClick={() => setShowScanner(true)}
                disabled={showScanner}
                color="primary"
              >
                {showScanner ? 'Scanning...' : 'Start Scanning'}
              </Button>
              <Button
                onClick={() => setShowScanner(false)}
                disabled={!showScanner}
                color="neutral"
                variant="outlined"
              >
                Stop Scanning
              </Button>
            </Stack>

            {/* Scanner Container */}
            <Stack direction="column" alignItems="center" justifyContent="center">
              {showScanner ? (
                <Html5QrcodePlugin
                  fps={20}
                  qrbox={undefined}
                  aspectRatio={1.0}
                  verbose={false}
                  qrCodeSuccessCallback={handleScanSuccess}
                  qrCodeErrorCallback={handleScanError}
                  formatsToSupport={undefined}
                />
              ) : (
                <Typography level="body-sm" color="neutral">
                  Click "Start Scanning" to begin
                </Typography>
              )}
            </Stack>
          </Card>

          {/* Scanned Barcode Display */}
          {scannedBarcode && (
            <Card variant="outlined" color="success">
              <Typography level="title-sm" sx={{ mb: 1 }}>
                Scanned Barcode
              </Typography>
              <Typography level="body-sm" sx={{ fontFamily: 'monospace', wordBreak: 'break-all' }}>
                {scannedBarcode}
              </Typography>
            </Card>
          )}

          {/* Slot IDs Input */}
          <Card variant="outlined">
            <Typography level="title-sm" sx={{ mb: 1 }}>
              Slot IDs (Hex Values)
            </Typography>
            <SlotIdSelect
              slotIds={slotIds}
              addSlotId={(slotId) => setSlotIds(prev => {
                const newSet = new Set(Array.from(prev));
                newSet.add(slotId);
                return newSet;
              })}
              deleteSlotId={(slotId) => setSlotIds(prev => {
                const newSet = new Set(Array.from(prev));
                newSet.delete(slotId);
                return newSet;
              })}
            />
            <Typography level="body-xs" color="neutral" sx={{ mt: 1 }}>
              Enter hex values. Examples: 30, 1A, 2B
            </Typography>
          </Card>

          {/* Action Buttons */}
          <Stack direction="row" spacing={1} sx={{ justifyContent: 'flex-end' }}>
            <Button
              variant="outlined"
              onClick={handleClose}
              disabled={isSubmitting}
            >
              Cancel
            </Button>
            <Button
              onClick={handleSubmit}
              disabled={!scannedBarcode || slotIds.size === 0 || isSubmitting}
              loading={isSubmitting}
              color="primary"
            >
              Add to Inventory
            </Button>
          </Stack>
        </Stack>
      </ModalDialog>
    </Modal>
  );
};

export default BarcodeScanner;
