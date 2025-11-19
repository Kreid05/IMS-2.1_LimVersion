import React, { useState, useEffect, useCallback } from "react";
import { useNavigate } from 'react-router-dom';
import "./materialsAuditLogs.css";
import Sidebar from "../../sidebar";
import DataTable from "react-data-table-component";
import ViewMaterialsLogModal from './Modals/viewMaterialsLogModal';
import Header from "../../header";
import { jwtDecode } from 'jwt-decode';
import { toast, ToastContainer } from 'react-toastify';
import 'react-toastify/dist/ReactToastify.css';
import loadingAnimation from "../../../assets/animation/loading.webm";

const API_BASE_URL = "http://127.0.0.1:8006";
const getAuthToken = () => localStorage.getItem("authToken");

function MaterialsAuditLogs() {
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
        // Hardcoded mock data for materials logs
        const mockLogs = [
            {
                block_id: "1",
                timestamp: "2023-10-01T10:00:00Z",
                action: "CREATE",
                user_id: "user1",
                MaterialID: "MAT001",
                MaterialName: "Steel Rod",
                MaterialQuantity: 100,
                MaterialDateAdded: "2023-09-30",
                Status: "Active",
                old_values: null,
                new_values: null,
                deduction_details: null
            },
            {
                block_id: "2",
                timestamp: "2023-10-02T11:00:00Z",
                action: "UPDATE",
                user_id: "user2",
                MaterialID: "MAT002",
                MaterialName: "Copper Wire",
                MaterialQuantity: 50,
                MaterialDateAdded: "2023-09-28",
                Status: "Active",
                old_values: { MaterialQuantity: 40 },
                new_values: { MaterialQuantity: 50 },
                deduction_details: null
            },
            {
                block_id: "3",
                timestamp: "2023-10-03T12:00:00Z",
                action: "DELETE",
                user_id: "user1",
                MaterialID: "MAT003",
                MaterialName: "Plastic Sheet",
                MaterialQuantity: 0,
                MaterialDateAdded: "2023-09-25",
                Status: "Inactive",
                old_values: null,
                new_values: null,
                deduction_details: null
            },
            {
                block_id: "4",
                timestamp: "2023-10-04T13:00:00Z",
                action: "CREATE",
                user_id: "user3",
                MaterialID: "MAT004",
                MaterialName: "Aluminum Foil",
                MaterialQuantity: 200,
                MaterialDateAdded: "2023-10-04",
                Status: "Active",
                old_values: null,
                new_values: null,
                deduction_details: null
            }
        ];

        setLogs(mockLogs);
        setLoading(false);
    }, []);

    useEffect(() => {
        fetchLogs();
    }, [fetchLogs]);

    const filteredSortedLogs = logs
        .filter((item) => {
            const matchesSearch = item.MaterialName.toLowerCase().includes(searchQuery.toLowerCase()) ||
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
        { name: "TIMESTAMP", selector: (row) => row.timestamp, width: "15%", center: false },
        { name: "USER", selector: (row) => row.user_id || "N/A", width: "12%", center: true },
        {
            name: "ACTION", selector: (row) => row.action, width: "14%", center: true,
            cell: (row) => {
                let className = "";
                if (row.action === "CREATE") className = "materials-action-create";
                else if (row.action === "UPDATE") className = "materials-action-update";
                else if (row.action === "DELETE") className = "materials-action-delete";
                else className = "materials-action-other";

                return <span className={className}>{row.action}</span>;
            }
        },
        { name: "MATERIAL NAME", selector: (row) => row.MaterialName, width: "20%", center: true },
        {
            name: "QUANTITY", selector: (row) => row.MaterialQuantity, width: "12%", center: true,
            cell: (row) => <span>{row.MaterialQuantity !== null ? row.MaterialQuantity : 'N/A'}</span>
        },
        { name: "DATE ADDED", selector: (row) => row.MaterialDateAdded || "N/A", width: "15%", center: true },
        { name: "STATUS", selector: (row) => row.Status, width: "12%", center: true },
    ];

    return (
        <div className="materials-audit-logs">
            <Sidebar />
            <div className="materials-roles">

                <Header pageTitle="Materials Audit Logs" />

                <div className="materials-audit-header">
                    <div className="materials-audit-bottom-row">
                        <input
                            type="text"
                            className="materials-audit-search-box"
                            placeholder="Search logs..."
                            value={searchQuery}
                            onChange={(e) => setSearchQuery(e.target.value)}
                        />
                        <div className="materials-filter-audit-container">
                            <label htmlFor="materials-filter-audit">Filter by Action: </label>
                            <select
                                id="materials-filter-audit"
                                className="materials-filter-audit-select"
                                value={filterAction}
                                onChange={(e) => setFilterAction(e.target.value)}
                            >
                                <option value="all">All</option>
                                <option value="CREATE">Create</option>
                                <option value="UPDATE">Update</option>
                                <option value="DELETE">Delete</option>

                            </select>
                        </div>

                        <div className="materials-date-filter-container">
                            <label htmlFor="materials-date-from">From:</label>
                            <input
                                type="date"
                                id="materials-date-from"
                                className="materials-date-filter-input"
                                value={dateFrom}
                                onChange={(e) => setDateFrom(e.target.value)}
                            />
                        </div>

                        <div className="materials-date-filter-container">
                            <label htmlFor="materials-date-to">To:</label>
                            <input
                                type="date"
                                id="materials-date-to"
                                className="materials-date-filter-input"
                                value={dateTo}
                                onChange={(e) => setDateTo(e.target.value)}
                            />
                        </div>
                    </div>
                </div>

                <div className="materials-audit-content">
                    {loading ? (
                        <div className="materials-loading-container">
                            <video
                                src={loadingAnimation}
                                autoPlay
                                loop
                                muted
                                className="materials-loading-animation"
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
                <ViewMaterialsLogModal
                    log={selectedLog}
                    onClose={() => setShowViewLogModal(false)}
                />
            )}

            <ToastContainer />
        </div>
    );
}

export default MaterialsAuditLogs;
