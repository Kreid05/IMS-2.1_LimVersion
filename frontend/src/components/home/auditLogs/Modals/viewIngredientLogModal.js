import React from 'react';
import './viewIngredientLogModal.css';

const ViewIngredientLogModal = ({ log, onClose }) => {
    const generatePDF = async () => {
        const script1 = document.createElement('script');
        script1.src = 'https://cdnjs.cloudflare.com/ajax/libs/jspdf/2.5.1/jspdf.umd.min.js';
        document.head.appendChild(script1);

        const script2 = document.createElement('script');
        script2.src = 'https://cdnjs.cloudflare.com/ajax/libs/jspdf-autotable/3.5.31/jspdf.plugin.autotable.min.js';
        document.head.appendChild(script2);

        await new Promise(resolve => {
            script2.onload = resolve;
        });

        const { jsPDF } = window.jspdf;

        const doc = new jsPDF({
            encryption: {
                userPassword: "BLEU2022CM",
                ownerPassword: "BLEU2022CM",
                userPermissions: ["print", "print-highres"]
            }
        });

        doc.setFillColor(75, 146, 157);
        doc.rect(0, 0, 210, 35, 'F');

        doc.setTextColor(255, 255, 255);
        doc.setFontSize(22);
        doc.setFont(undefined, 'bold');
        doc.text('INGREDIENT LOG REPORT', 105, 15, { align: 'center' });

        doc.setFontSize(10);
        doc.setFont(undefined, 'normal');
        doc.text(`Generated: ${new Date().toLocaleString()}`, 105, 29, { align: 'center' });

        let yPos = 45;

        doc.setTextColor(0, 0, 0);
        doc.setFontSize(9);
        doc.setFont(undefined, 'italic');
        doc.text('CLASSIFICATION: INTERNAL USE ONLY', 105, yPos, { align: 'center' });
        yPos += 10;

        doc.setFontSize(14);
        doc.setFont(undefined, 'bold');
        doc.setTextColor(75, 146, 157);
        doc.text('BASIC INFORMATION', 14, yPos);
        yPos += 2;
        doc.setDrawColor(75, 146, 157);
        doc.setLineWidth(0.5);
        doc.line(14, yPos, 196, yPos);
        yPos += 8;

        doc.autoTable({
            startY: yPos,
            head: [['Field', 'Value']],
            body: [
                ['Block ID', log.block_id],
                ['Timestamp', log.timestamp],
                ['Action', log.action],
                ['User ID', log.user_id || 'N/A']
            ],
            theme: 'grid',
            headStyles: { fillColor: [75, 146, 157], textColor: [255, 255, 255], fontStyle: 'bold' },
            styles: { fontSize: 10, cellPadding: 4 },
            columnStyles: {
                0: { fontStyle: 'bold', fillColor: [248, 254, 255] },
                1: { cellWidth: 120 }
            },
            margin: { left: 14, right: 14 }
        });

        yPos = doc.lastAutoTable.finalY + 12;

        doc.setFontSize(14);
        doc.setFont(undefined, 'bold');
        doc.setTextColor(75, 146, 157);
        doc.text('INGREDIENT INFORMATION', 14, yPos);
        yPos += 2;
        doc.line(14, yPos, 196, yPos);
        yPos += 8;

        const ingredientBody = [
            ['Ingredient ID', log.IngredientID],
            ['Ingredient Name', log.IngredientName],
            ['Amount', log.Amount !== null ? parseFloat(log.Amount).toFixed(2) : 'N/A'],
            ['Measurement', log.Measurement],
            ['Best Before Date', log.BestBeforeDate || 'N/A'],
            ['Expiration Date', log.ExpirationDate || 'N/A'],
            ['Status', log.Status || 'N/A']
        ];

        doc.autoTable({
            startY: yPos,
            head: [['Field', 'Value']],
            body: ingredientBody,
            theme: 'grid',
            headStyles: { fillColor: [75, 146, 157], textColor: [255, 255, 255], fontStyle: 'bold' },
            styles: { fontSize: 10, cellPadding: 4 },
            columnStyles: {
                0: { fontStyle: 'bold', fillColor: [248, 254, 255], cellWidth: 50 },
                1: { cellWidth: 132 }
            },
            margin: { left: 14, right: 14 }
        });

        yPos = doc.lastAutoTable.finalY + 12;

        if (log.action === 'UPDATE' && (log.old_values || log.new_values)) {
            if (yPos > 240) {
                doc.addPage();
                yPos = 20;
            }

            doc.setFontSize(14);
            doc.setFont(undefined, 'bold');
            doc.setTextColor(75, 146, 157);
            doc.text('CHANGE HISTORY', 14, yPos);
            yPos += 2;
            doc.line(14, yPos, 196, yPos);
            yPos += 8;

            const changes = getChanges(log.old_values, log.new_values);
            if (changes.length > 0) {
                doc.autoTable({
                    startY: yPos,
                    head: [['Field', 'Old Value', 'New Value']],
                    body: changes,
                    theme: 'grid',
                    headStyles: { fillColor: [75, 146, 157], textColor: [255, 255, 255], fontStyle: 'bold' },
                    styles: { fontSize: 9, cellPadding: 4 },
                    columnStyles: {
                        0: { fontStyle: 'bold', fillColor: [248, 254, 255], cellWidth: 45 },
                        1: { cellWidth: 65 },
                        2: { cellWidth: 65 }
                    },
                    margin: { left: 14, right: 14 }
                });
            }
        }

        if (log.deduction_details) {
            if (yPos > 240) {
                doc.addPage();
                yPos = 20;
            }

            doc.setFontSize(14);
            doc.setFont(undefined, 'bold');
            doc.setTextColor(75, 146, 157);
            doc.text('DEDUCTION DETAILS', 14, yPos);
            yPos += 2;
            doc.line(14, yPos, 196, yPos);
            yPos += 8;

            const deductionData = typeof log.deduction_details === 'string' 
                ? JSON.parse(log.deduction_details) 
                : log.deduction_details;

            const deductionBody = Object.entries(deductionData).map(([key, value]) => [
                formatFieldName(key),
                formatValue(value)
            ]);

            doc.autoTable({
                startY: yPos,
                head: [['Field', 'Value']],
                body: deductionBody,
                theme: 'grid',
                headStyles: { fillColor: [75, 146, 157], textColor: [255, 255, 255], fontStyle: 'bold' },
                styles: { fontSize: 9, cellPadding: 4 },
                columnStyles: {
                    0: { fontStyle: 'bold', fillColor: [248, 254, 255], cellWidth: 50 },
                    1: { cellWidth: 132 }
                },
                margin: { left: 14, right: 14 }
            });
        }

        const pageCount = doc.internal.getNumberOfPages();
        for (let i = 1; i <= pageCount; i++) {
            doc.setPage(i);
            doc.setFontSize(8);
            doc.setTextColor(128, 128, 128);
            doc.text(`Page ${i} of ${pageCount}`, 105, 285, { align: 'center' });
        }

        doc.save(`Ingredient_Log_${log.IngredientID}_${Date.now()}.pdf`);
    };

    const getChanges = (oldValues, newValues) => {
        const changes = [];
        if (!oldValues || !newValues) return changes;

        const allKeys = new Set([...Object.keys(oldValues), ...Object.keys(newValues)]);

        allKeys.forEach(key => {
            const oldVal = oldValues[key];
            const newVal = newValues[key];

            if (JSON.stringify(oldVal) !== JSON.stringify(newVal)) {
                changes.push([
                    formatFieldName(key),
                    formatValue(oldVal),
                    formatValue(newVal)
                ]);
            }
        });

        return changes;
    };

    const formatFieldName = (key) => {
        return key.replace(/([A-Z])/g, ' $1').replace(/^./, str => str.toUpperCase()).trim();
    };

    const formatValue = (value) => {
        if (value === null || value === undefined) return 'N/A';
        if (Array.isArray(value)) return value.join(', ');
        if (typeof value === 'object') return JSON.stringify(value);
        return String(value);
    };

    const renderChanges = () => {
        const changes = getChanges(log.old_values, log.new_values);

        if (changes.length === 0) {
            return <p className="ing-modal-no-changes">No changes detected</p>;
        }

        return (
            <div className="ing-modal-changes-grid">
                {changes.map(([field, oldVal, newVal], index) => (
                    <div key={index} className="ing-modal-change-item">
                        <div className="ing-modal-change-field">{field}</div>
                        <div className="ing-modal-change-values">
                            <div className="ing-modal-change-value-box ing-modal-old-value">
                                <span className="ing-modal-change-label">Old:</span>
                                <span className="ing-modal-change-text">{oldVal}</span>
                            </div>
                            <div className="ing-modal-change-arrow">→</div>
                            <div className="ing-modal-change-value-box ing-modal-new-value">
                                <span className="ing-modal-change-label">New:</span>
                                <span className="ing-modal-change-text">{newVal}</span>
                            </div>
                        </div>
                    </div>
                ))}
            </div>
        );
    };

    const renderDeductionDetails = () => {
        if (!log.deduction_details) return null;

        const deductionData = typeof log.deduction_details === 'string'
            ? JSON.parse(log.deduction_details)
            : log.deduction_details;

        return (
            <div className="ing-modal-deduction-grid">
                {Object.entries(deductionData).map(([key, value], index) => (
                    <div key={index} className="ing-modal-detail-item">
                        <span className="ing-modal-label">{formatFieldName(key)}:</span>
                        <span className="ing-modal-value">{formatValue(value)}</span>
                    </div>
                ))}
            </div>
        );
    };

    return (
        <div className="ing-modal-overlay" onClick={onClose}>
            <div className="ing-modal-content" onClick={(e) => e.stopPropagation()}>
                <div className="ing-modal-header">
                    <h2>Ingredient Log Details</h2>
                    <button className="ing-modal-close-btn" onClick={onClose}>×</button>
                </div>

                <div className="ing-modal-body">
                    <div className="ing-modal-section">
                        <h3>Basic Information</h3>
                        <div className="ing-modal-details-grid">
                            <div className="ing-modal-detail-item">
                                <span className="ing-modal-label">Block ID:</span>
                                <span className="ing-modal-value">{log.block_id}</span>
                            </div>
                            <div className="ing-modal-detail-item">
                                <span className="ing-modal-label">Timestamp:</span>
                                <span className="ing-modal-value">{log.timestamp}</span>
                            </div>
                            <div className="ing-modal-detail-item">
                                <span className="ing-modal-label">Action:</span>
                                <span className={`ing-modal-value ing-modal-action-badge ${log.action.toLowerCase()}`}>
                                    {log.action}
                                </span>
                            </div>
                            <div className="ing-modal-detail-item">
                                <span className="ing-modal-label">User ID:</span>
                                <span className="ing-modal-value">{log.user_id || 'N/A'}</span>
                            </div>
                        </div>
                    </div>

                    <div className="ing-modal-section">
                        <h3>Ingredient Information</h3>
                        <div className="ing-modal-details-grid">
                            <div className="ing-modal-detail-item">
                                <span className="ing-modal-label">Ingredient ID:</span>
                                <span className="ing-modal-value">{log.IngredientID}</span>
                            </div>
                            <div className="ing-modal-detail-item">
                                <span className="ing-modal-label">Ingredient Name:</span>
                                <span className="ing-modal-value">{log.IngredientName}</span>
                            </div>
                            <div className="ing-modal-detail-item">
                                <span className="ing-modal-label">Amount:</span>
                                <span className="ing-modal-value">
                                    {log.Amount !== null ? parseFloat(log.Amount).toFixed(2) : 'N/A'}
                                </span>
                            </div>
                            <div className="ing-modal-detail-item">
                                <span className="ing-modal-label">Measurement:</span>
                                <span className="ing-modal-value">{log.Measurement}</span>
                            </div>
                            <div className="ing-modal-detail-item">
                                <span className="ing-modal-label">Best Before Date:</span>
                                <span className="ing-modal-value">{log.BestBeforeDate || 'N/A'}</span>
                            </div>
                            <div className="ing-modal-detail-item">
                                <span className="ing-modal-label">Expiration Date:</span>
                                <span className="ing-modal-value">{log.ExpirationDate || 'N/A'}</span>
                            </div>
                            <div className="ing-modal-detail-item">
                                <span className="ing-modal-label">Status:</span>
                                <span className="ing-modal-value">{log.Status || 'N/A'}</span>
                            </div>
                        </div>
                    </div>

                    {log.action === 'UPDATE' && (log.old_values || log.new_values) && (
                        <div className="ing-modal-section">
                            <h3>Change History</h3>
                            {renderChanges()}
                        </div>
                    )}

                    {log.deduction_details && (
                        <div className="ing-modal-section">
                            <h3>Deduction Details</h3>
                            {renderDeductionDetails()}
                        </div>
                    )}
                </div>

                <div className="ing-modal-footer">
                    <button className="ing-modal-btn-export" onClick={generatePDF}>
                        <svg className="ing-modal-export-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                            <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"></path>
                            <polyline points="14 2 14 8 20 8"></polyline>
                            <line x1="12" y1="18" x2="12" y2="12"></line>
                            <line x1="9" y1="15" x2="15" y2="15"></line>
                        </svg>
                        Export PDF
                    </button>
                </div>
            </div>
        </div>
    );
};

export default ViewIngredientLogModal;