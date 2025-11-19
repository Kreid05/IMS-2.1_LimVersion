import React, { useState, useEffect, useCallback } from "react";
import { useNavigate } from 'react-router-dom';
import "./merchandiseAuditLogs.css";
import Sidebar from "../../sidebar";
import DataTable from "react-data-table-component";
import ViewMerchandiseLogModal from './Modals/viewMerchandiseLogModal';
import Header from "../../header";
import { jwtDecode } from 'jwt-decode';
import { toast, ToastContainer } from 'react-toastify';
import 'react-toastify/dist/ReactToastify.css';
import loadingAnimation from "../../../assets/animation/loading.webm";

const API_BASE_URL = "http://127.0.0.1:8006";
const getAuthToken = () => localStorage.getItem("authToken");

function MerchandiseAuditLogs() {
    const [searchQuery, setSearchQuery] = useState('');
    const [dateFrom, setDateFrom] = useState('');
    const [dateTo, setDateTo] = useState('');
    const [logs, setLogs] = useState([]);
    const navigate = useNavigate();
    const [loggedInUserDisplay, setLoggedInUserDisplay] = useState({ role: "User", name: "Current User" });
    const [filterAction, setFilterAction] = useState("all");
    const [loading, setLoading] = useState(true);
    const [showViewLogModal, setShowViewLogModal] = useState(false);
    const [selectedLog, setSelectedLog] = useState(null);

    const handleLogout = useCallback(() => {
        localStorage.removeItem('authToken');
        localStorage.removeItem('username');
        navigate('/');
    }, [navigate]);

    useEffect(() => {
        const token = getAuthToken();
        const storedUsername = localStorage.getItem("username");

        if (token && storedUsername) {
            try {
                const decodedToken = jwtDecode(token);
                setLoggedInUserDisplay({
                    name: storedUsername,
                    role: decodedToken.role || "User"
                });
            } catch (error) {
                console.error("Error decoding token:", error);
                handleLogout();
            }
        } else {
            console.log("No session found. Redirecting to login.");
            navigate('/');
        }
    }, [navigate, handleLogout]);

    const fetchLogs = useCallback(async () => {
        const token = getAuthToken();
        if (!token) {
            toast.error("Authentication token not found.");
            handleLogout();
            return;
        }
        setLoading(true);
        try {
            const response = await fetch(`${API_BASE_URL}/blockchain/merchandise`, {
                headers: { Authorization: `Bearer ${token}` },
            });

            if (!response.ok) {
                const errorData = await response.json();
                throw new Error(errorData.detail || "Failed to fetch merchandise logs.");
            }

            const data = await response.json();
            setLogs(data);
        } catch (error) {
            console.error("Error fetching merchandise logs:", error);
            toast.error("Failed to load merchandise logs.");
        }
        setLoading(false);
    }, [handleLogout]);

    useEffect(() => {
        fetchLogs();
    }, [fetchLogs]);

    const filteredSortedLogs = logs
        .filter((item) => {
            const matchesSearch = item.MerchandiseName.toLowerCase().includes(searchQuery.toLowerCase()) ||
                item.action.toLowerCase().includes(searchQuery.toLowerCase()) ||
                (item.user_id && item.user_id.toString().includes(searchQuery));
            const matchesAction = filterAction === "all" || item.action === filterAction;

            let matchesDateRange = true;
            if (dateFrom || dateTo) {
                const logDate = new Date(item.timestamp);
                logDate.setHours(0, 0, 0, 0);

                if (dateFrom) {
                    const fromDate = new Date(dateFrom);
                    fromDate.setHours(0, 0, 0, 0);
                    matchesDateRange = matchesDateRange && logDate >= fromDate;
                }

                if (dateTo) {
                    const toDate = new Date(dateTo);
                    toDate.setHours(0, 0, 0, 0);
                    matchesDateRange = matchesDateRange && logDate <= toDate;
                }
            }

            return matchesSearch && matchesAction && matchesDateRange;
        })
        .sort((a, b) => {
            const dateA = new Date(a.timestamp);
            const dateB = new Date(b.timestamp);
            return dateB - dateA;
        });

    const handleView = (log) => {
        setSelectedLog(log);
        setShowViewLogModal(true);
    };

    const columns = [
        { name: "TIMESTAMP", selector: (row) => row.timestamp, width: "12%", center: false },
        { name: "USER", selector: (row) => row.user_id || "N/A", width: "10%", center: true },
        {
            name: "ACTION", selector: (row) => row.action, width: "14%", center: true,
            cell: (row) => {
                let className = "";
                if (row.action === "CREATE") className = "merch-action-create";
                else if (row.action === "UPDATE") className = "merch-action-update";
                else if (row.action === "DELETE") className = "merch-action-delete";
                else className = "merch-action-other";

                return <span className={className}>{row.action}</span>;
            }
        },
        { name: "MERCHANDISE NAME", selector: (row) => row.MerchandiseName, width: "16%", center: true },
        {
            name: "QUANTITY", selector: (row) => row.MerchandiseQuantity, width: "10%", center: true,
            cell: (row) => <span>{row.MerchandiseQuantity !== null ? row.MerchandiseQuantity : 'N/A'}</span>
        },
        {
            name: "PRICE", selector: (row) => row.MerchandisePrice, width: "12%", center: true,
            cell: (row) => <span>₱{row.MerchandisePrice !== null ? parseFloat(row.MerchandisePrice).toFixed(2) : 'N/A'}</span>
        },
        { name: "DATE ADDED", selector: (row) => row.MerchandiseDateAdded || "N/A", width: "14%", center: true },
        { name: "STATUS", selector: (row) => row.Status, width: "12%", center: true },
    ];

    return (
        <div className="merchandise-audit-logs">
            <Sidebar />
            <div className="merch-roles">

                <Header pageTitle="Merchandise Audit Logs" />

                <div className="merch-audit-header">
                    <div className="merch-audit-bottom-row">
                        <input
                            type="text"
                            className="merch-audit-search-box"
                            placeholder="Search logs..."
                            value={searchQuery}
                            onChange={(e) => setSearchQuery(e.target.value)}
                        />
                        <div className="merch-filter-audit-container">
                            <label htmlFor="merch-filter-audit">Filter by Action: </label>
                            <select
                                id="merch-filter-audit"
                                className="merch-filter-audit-select"
                                value={filterAction}
                                onChange={(e) => setFilterAction(e.target.value)}
                            >
                                <option value="all">All</option>
                                <option value="CREATE">Create</option>
                                <option value="UPDATE">Update</option>
                                <option value="DELETE">Delete</option>
                               
                            </select>
                        </div>

                        <div className="merch-date-filter-container">
                            <label htmlFor="merch-date-from">From:</label>
                            <input
                                type="date"
                                id="merch-date-from"
                                className="merch-date-filter-input"
                                value={dateFrom}
                                onChange={(e) => setDateFrom(e.target.value)}
                            />
                        </div>

                        <div className="merch-date-filter-container">
                            <label htmlFor="merch-date-to">To:</label>
                            <input
                                type="date"
                                id="merch-date-to"
                                className="merch-date-filter-input"
                                value={dateTo}
                                onChange={(e) => setDateTo(e.target.value)}
                            />
                        </div>
                    </div>
                </div>

                <div className="merch-audit-content">
                    {loading ? (
                        <div className="merch-loading-container">
                            <video
                                src={loadingAnimation}
                                autoPlay
                                loop
                                muted
                                className="merch-loading-animation"
                            />
                        </div>
                    ) : (
                        <DataTable
                            columns={columns}
                            data={filteredSortedLogs}
                            striped
                            highlightOnHover
                            responsive
                            pagination
                            paginationPerPage={9}
                            paginationRowsPerPageOptions={[9, 10, 15, 20]}
                            onRowClicked={handleView}
                            customStyles={{
                                headCells: {
                                    style: {
                                        backgroundColor: "#4B929D",
                                        color: "#fff",
                                        fontWeight: "600",
                                        fontSize: "14px",
                                        padding: "12px",
                                        textTransform: "UPPERCASE",
                                        textAlign: "center",
                                        letterSpacing: "1px",
                                    },
                                },
                                rows: {
                                    style: {
                                        minHeight: "55px",
                                        cursor: "pointer",
                                    },
                                },
                            }}
                            noDataComponent={<div>No logs found.</div>}
                        />
                    )}
                </div>
            </div>

            {showViewLogModal && selectedLog && (
                <ViewMerchandiseLogModal
                    log={selectedLog}
                    onClose={() => setShowViewLogModal(false)}
                />
            )}

            <ToastContainer />
        </div>
    );
}

export default MerchandiseAuditLogs;